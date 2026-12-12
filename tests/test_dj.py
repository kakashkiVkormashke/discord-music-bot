import asyncio
import threading
import time
import wave
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import imageio_ffmpeg
import pytest

import bot
import dj
from dj_store import DJStore, identity, track_key


def track(key='abcdefghijk', duration=180, title='Artist - Song', **extra):
    return {'id': key, 'title': title, 'duration': duration, 'artist': 'Artist',
            'webpage_url': 'https://youtube.com/watch?v=' + key,
            'url': 'https://media.example/signed?secret=123', **extra}


@pytest.fixture
def db(tmp_path):
    store = DJStore(tmp_path / 'preferences.sqlite3')
    yield store
    store.close()


@pytest.fixture
def client(monkeypatch, tmp_path):
    monkeypatch.setattr(dj, 'DJ_DATA_PATH', tmp_path / 'radio.sqlite3')
    monkeypatch.setattr(bot.MusicBot, 'load_channels', lambda self: {})
    return bot.MusicBot()


def test_votes_are_idempotent_and_can_be_changed(db):
    info = track()
    assert db.rate(1, info, 'normal', 7, 'play1', 1) == 6
    assert db.rate(1, info, 'normal', 7, 'play1', 1) == 6
    assert db.rate(1, info, 'normal', 7, 'play1', -1) == 4
    assert db.rate(1, info, 'normal', 7, 'play1', 0) == 5


def test_ratings_isolated_by_guild_and_mode_and_gradually_block(db):
    info = track()
    for play in range(5):
        db.rate(1, info, 'night', 7+play, str(play), -1)
    assert db.score(1, info['id'], 'night') == 0
    assert db.score(1, info['id'], 'normal') == 5
    assert db.score(2, info['id'], 'night') == 5
    assert not dj.radio_allowed(info, [], score=0)


def test_database_survives_reopen_without_signed_urls(tmp_path):
    path = tmp_path / 'data/radio.sqlite3'
    db = DJStore(path)
    db.rate(1, track(), 'gaming', 7, 'play1', 1)
    db.remember(1, track(), played=True)
    db.close()
    db = DJStore(path)
    try:
        assert db.score(1, 'abcdefghijk', 'gaming') == 6
        assert len(db.recent(1)) == 1
        assert db.seeds(1, 7, 'gaming')[0]['webpage_url'].startswith('https://youtube.com/')
        assert 'secret=123' not in str([tuple(row) for row in db.db.execute('SELECT * FROM tracks')])
    finally:
        db.close()


def test_recent_25_include_manual_tracks_and_then_expire(db):
    first = track()
    db.remember(1, first, played=True)
    assert not dj.radio_allowed(first, db.recent(1))
    for n in range(25):
        db.remember(1, track(str(n), title=f'Other song {n}'), played=True)
    assert len(db.recent(1)) == 25
    assert dj.radio_allowed(first, db.recent(1))


def test_alternate_video_of_same_song_is_also_a_repeat(db):
    original = track(title='Artist - Song (Official Video)')
    db.remember(1, original, played=True)
    assert not dj.radio_allowed(track('secondvideo', title='Artist - Song [Lyrics]'), db.recent(1))


@pytest.mark.parametrize('duration,allowed', [(0,False),(None,False),(300,True),(300.1,False),(600,False)])
def test_duration_limit_only_radio(duration, allowed):
    assert dj.radio_allowed(track(duration=duration), []) is allowed


@pytest.mark.parametrize('extra', [{'is_live':True}, {'live_status':'is_upcoming'}, {'availability':'private'}])
def test_radio_rejects_live_and_private(extra):
    assert not dj.radio_allowed(track(**extra), [])


def test_tags_and_seed_users_are_independent(db):
    db.tag(1, track(), 'fun')
    assert db.seeds(1, 99, 'fun')
    assert not db.seeds(1, 99, 'night')
    db.rate(1, track('another_key'), 'night', 7, '1', 1)
    assert db.seeds(1, 7, 'night')
    assert not db.seeds(1, 8, 'night')
    assert db.seeds(1, None, 'night')


@pytest.mark.parametrize('text,result', [
    ('ночной вайб',('mode','night')), ('под игры',('mode','gaming')),
    ('угарчик чисто',('mode','fun')), ('обычное радио',('mode','normal')),
    ('радио Кино',('radio','кино')), ('больше русского рока',('direction','русского рока')),
    ('выключи радио',('radio_off','')), ('разговор с друзьями',None),
])
def test_natural_commands(text,result):
    assert dj.parse_dj(text) == result


def voice_fixture():
    member = SimpleNamespace(id=7, bot=False, display_name='Listener')
    target = Mock(spec=bot.discord.VoiceChannel)
    target.members = [member]
    member.voice = SimpleNamespace(channel=target)
    voice = Mock(channel=target)
    voice.is_connected.return_value = True
    voice.is_playing.return_value = False
    voice.is_paused.return_value = False
    voice.disconnect = AsyncMock()
    guild = SimpleNamespace(id=1, voice_client=voice)
    channel = SimpleNamespace(id=dj.DJ_CHANNEL_ID, guild=guild)
    return member, target, voice, guild, channel


async def test_mode_change_keeps_current_song_and_manual_queue(client):
    member,target,voice,guild,channel = voice_fixture()
    state = bot.GuildState(voice=voice)
    state.current = 'Playing song'
    state.queue.put_nowait((channel,'manual','manual'))
    source = Mock()
    state.radio.prepared = {'source':source}
    result = await client.dj_action(guild, member, channel, state, 'mode', 'night')
    assert state.radio.enabled and state.radio.mode == 'night'
    assert state.current == 'Playing song' and state.queue.qsize() == 1
    source.cleanup.assert_called_once()
    voice.stop.assert_not_called()
    await client.close()


async def test_radio_off_keeps_manual_queue_and_current(client):
    member,target,voice,guild,channel = voice_fixture()
    state = bot.GuildState(voice=voice)
    state.radio.enabled = True
    state.queue.put_nowait((channel,'manual','manual'))
    await client.dj_action(guild,member,channel,state,'radio_off')
    assert not state.radio.enabled and state.queue.qsize() == 1
    voice.stop.assert_not_called()
    await client.close()


async def test_old_card_cannot_skip_next_song(client):
    state = bot.GuildState()
    state.radio.token = 'new-play'
    state.radio.current = track()
    client.state_for = lambda _: state
    interaction = SimpleNamespace(guild=SimpleNamespace(id=1), response=SimpleNamespace(defer=AsyncMock()),
                                  followup=SimpleNamespace(send=AsyncMock()))
    client.dj_transport = AsyncMock()
    await client.dj_click(interaction,1,'skip','old-play')
    client.dj_transport.assert_not_called()
    assert 'закончился' in interaction.followup.send.await_args.args[0]
    await client.close()


async def test_one_click_skips_without_votes(client):
    member,target,voice,guild,channel = voice_fixture()
    state = bot.GuildState(voice=voice)
    state.radio.current = track()
    state.radio.token = 'active'
    client.state_for = lambda _:state
    interaction = SimpleNamespace(guild=guild,user=member,channel=channel,
        response=SimpleNamespace(defer=AsyncMock()),followup=SimpleNamespace(send=AsyncMock()))
    await client.dj_click(interaction,1,'skip','active')
    voice.stop.assert_called_once()
    assert state.generation == 1
    await client.close()


async def test_outsider_cannot_skip(client):
    member,target,voice,guild,channel = voice_fixture()
    member.voice.channel = object()
    state = bot.GuildState(voice=voice)
    state.radio.current = track()
    state.radio.token = 'active'
    client.state_for = lambda _:state
    interaction = SimpleNamespace(guild=guild,user=member,channel=channel,
        response=SimpleNamespace(defer=AsyncMock()),followup=SimpleNamespace(send=AsyncMock()))
    await client.dj_click(interaction,1,'skip','active')
    voice.stop.assert_not_called()
    await client.close()


async def test_manual_requests_repeat_and_have_no_duration_limit(client,monkeypatch):
    member,target,voice,guild,channel = voice_fixture()
    state = bot.GuildState(voice=voice)
    client.state_for = lambda _:state
    client.should_handle_channel = lambda _:True
    client.say = AsyncMock()
    for n in range(3):
        message = SimpleNamespace(id=n,author=member,guild=guild,channel=channel,
                                  content='поставь https://youtube.com/watch?v=abcdefghijk')
        await client.on_message(message)
    assert state.queue.qsize() == 3
    assert len({item[1] for item in state.queue._queue}) == 1
    await client.close()


async def test_ms_channel_still_handled_when_lool_configured(client):
    channel = Mock(spec=bot.discord.TextChannel)
    channel.name = 'music_ms'
    channel.id = 123
    channel.guild = SimpleNamespace(id=1)
    client.channels[1] = 999
    assert client.should_handle_channel(channel)
    await client.close()


async def test_playlist_batches_precede_radio_and_invalidate_decoder(client):
    state = bot.GuildState()
    state.radio.enabled = True
    source = Mock()
    state.radio.prepared = {'source':source}
    state.playlist = bot.PlaylistSession('playlist', [(str(n),f'track {n}') for n in range(60)])
    added,left = client.enqueue_playlist_batch(state, None)
    assert (added,left) == (25,35)
    assert state.queue.qsize() == 25
    source.cleanup.assert_called_once()
    added,left = client.enqueue_playlist_batch(state, None)
    assert (added,left) == (25,10)
    assert [item[1] for item in state.queue._queue] == [str(n) for n in range(50)]
    await client.close()


async def test_empty_voice_pauses_then_leaves_and_return_resumes(client,monkeypatch):
    member,target,voice,guild,channel = voice_fixture()
    state = bot.GuildState(voice=voice)
    state.radio.enabled = True
    target.members = []
    voice.is_playing.return_value = True
    await client.dj_empty_check(state)
    voice.pause.assert_called_once()
    target.members = [member]
    voice.is_paused.return_value = True
    await client.dj_empty_check(state)
    voice.resume.assert_called_once()
    target.members = []
    state.radio.empty_since = time.monotonic() - 301
    await client.dj_empty_check(state)
    voice.disconnect.assert_awaited_once()
    assert not state.radio.enabled
    await client.close()


async def test_controls_have_persistent_panel_and_all_modes(client):
    view = dj.Controls(client,1)
    assert view.is_persistent()
    select = next(item for item in view.children if isinstance(item,bot.discord.ui.Select))
    assert {option.value for option in select.options} == set(dj.MODES)
    view.stop()
    await client.close()


async def test_selection_rechecks_duration_score_and_rotates_listeners(client,monkeypatch):
    member,target,voice,guild,channel = voice_fixture()
    target.members.append(SimpleNamespace(id=8,bot=False,display_name='Second'))
    state = bot.GuildState(voice=voice)
    state.radio.enabled = True
    state.radio.channel = channel
    client.say = AsyncMock()
    search = Mock(return_value=[track('bad',duration=301),track()])
    monkeypatch.setattr(dj,'search_radio',search)
    item = await client.dj_next(1,state)
    assert item['candidate']['id'] == 'abcdefghijk'
    assert 'Listener' in item['reason']
    state.radio.candidates.clear()
    item = await client.dj_next(1,state)
    assert 'Second' in item['reason']
    await client.close()


async def test_radio_prefetch_decodes_real_first_frame_and_cleans_on_cancel(client,monkeypatch,tmp_path):
    member,target,voice,guild,channel = voice_fixture()
    state = bot.GuildState(voice=voice)
    state.radio.enabled = True
    state.radio.channel = channel
    info = track()
    wav = tmp_path / 'tone.wav'
    with wave.open(str(wav),'wb') as output:
        output.setparams((1,2,48000,0,'NONE','not compressed'))
        output.writeframes(b'\x01\x00' * 4800)
    client.dj_next = AsyncMock(return_value={'candidate':info,'reason':'test','revision':0})
    monkeypatch.setattr(bot,'extract',lambda _:info)
    original = bot.DiagnosticPCM
    def local_source(url,**kwargs):
        return original(str(wav),playback_id='prefetch-test',executable=imageio_ffmpeg.get_ffmpeg_exe())
    monkeypatch.setattr(bot,'DiagnosticPCM',local_source)
    client.dj_prefetch(1,state)
    task = state.radio.preparing
    await asyncio.wait_for(task,5)
    source = state.radio.prepared['source']
    process = source.source._process
    assert len(source.read()) == 3840
    assert not source.is_opus()
    client.dj_invalidate(state)
    assert process.poll() is not None
    await client.close()


async def test_manual_queue_wins_over_prepared_radio(client,monkeypatch):
    member,target,voice,guild,channel = voice_fixture()
    state = bot.GuildState(voice=voice)
    state.radio.enabled = True
    state.radio.channel = channel
    prepared_source = Mock()
    state.radio.prepared = {'info':track('radio_track'),'revision':0,'at':time.monotonic(),
                            'reason':'auto','source':prepared_source}
    state.queue.put_nowait((channel,'manual long','manual long'))
    extracted = []
    def extract(query):
        extracted.append(query)
        return track('manual',duration=10000)
    monkeypatch.setattr(bot,'extract',extract)
    monkeypatch.setattr(bot,'DiagnosticPCM',lambda *a,**k:Mock())
    client.dj_card = AsyncMock()
    client.say = AsyncMock()
    client.dj_prefetch = Mock()
    played = asyncio.Event()
    def play(source,after):
        played.set()
    voice.play.side_effect = play
    worker = asyncio.create_task(client.player(1,state))
    try:
        await asyncio.wait_for(played.wait(),3)
        assert extracted == ['manual long']
        assert voice.play.call_args.args[0] is not prepared_source
    finally:
        worker.cancel()
        await asyncio.gather(worker,return_exceptions=True)
        client.dj_invalidate(state)
        await client.close()


async def until(predicate):
    async def wait():
        while not predicate():
            await asyncio.sleep(0.005)
    await asyncio.wait_for(wait(),3)


async def test_slow_playlist_does_not_reorder_manual_requests(client,monkeypatch):
    member,target,voice,guild,channel = voice_fixture()
    state = bot.GuildState(voice=voice)
    client.state_for = lambda _:state
    client.say = AsyncMock()
    started, release = threading.Event(),threading.Event()
    def playlist(query):
        started.set()
        assert release.wait(3)
        return {'title':'Playlist','items':[('first','first'),('second','second')]}
    monkeypatch.setattr(bot,'extract_playlist',playlist)
    first = SimpleNamespace(id=1,author=member,guild=guild,channel=channel,
        content='поставь https://youtube.com/playlist?list=PLabc')
    second = SimpleNamespace(id=2,author=member,guild=guild,channel=channel,content='поставь last')
    task1 = asyncio.create_task(client.on_message(first))
    assert await asyncio.to_thread(started.wait,3)
    task2 = asyncio.create_task(client.on_message(second))
    await until(lambda:state.manual_pending == 2)
    assert state.queue.empty()
    release.set()
    await asyncio.gather(task1,task2)
    assert [item[1] for item in state.queue._queue] == ['first','second','last']
    assert state.manual_pending == 0
    await client.close()


async def test_stop_cancels_playlist_that_is_still_being_extracted(client,monkeypatch):
    member,target,voice,guild,channel = voice_fixture()
    state = bot.GuildState(voice=voice)
    client.state_for = lambda _:state
    client.say = AsyncMock()
    started,release = threading.Event(),threading.Event()
    def playlist(query):
        started.set()
        assert release.wait(3)
        return {'title':'Playlist','items':[('old','old')]}
    monkeypatch.setattr(bot,'extract_playlist',playlist)
    task = asyncio.create_task(client.on_message(SimpleNamespace(id=1,author=member,guild=guild,
        channel=channel,content='поставь https://youtube.com/playlist?list=PLabc')))
    assert await asyncio.to_thread(started.wait,3)
    await client.on_message(SimpleNamespace(id=2,author=member,guild=guild,channel=channel,content='стоп'))
    release.set()
    await task
    assert state.queue.empty()
    assert state.voice is None
    await client.close()


async def test_late_old_audio_callback_cannot_finish_the_next_track(client,monkeypatch):
    member,target,voice,guild,channel = voice_fixture()
    state = bot.GuildState(voice=voice)
    state.queue.put_nowait((channel,'first','first'))
    state.queue.put_nowait((channel,'second','second'))
    monkeypatch.setattr(bot,'extract',lambda query:track(query,title=query))
    monkeypatch.setattr(bot,'DiagnosticPCM',lambda *a,**k:Mock())
    client.dj_card = AsyncMock()
    client.say = AsyncMock()
    callbacks = []
    voice.play.side_effect = lambda source,after:callbacks.append(after)
    task = asyncio.create_task(client.player(1,state))
    try:
        await until(lambda:len(callbacks)==1)
        callbacks[0](None)
        await until(lambda:len(callbacks)==2)
        callbacks[0](None)
        await asyncio.sleep(0.03)
        assert state.current == 'second'
        assert not task.done()
        callbacks[1](None)
        await asyncio.wait_for(state.queue.join(),3)
    finally:
        task.cancel()
        await asyncio.gather(task,return_exceptions=True)
        await client.close()


async def test_old_button_waiting_on_lock_cannot_skip_next_song(client):
    member,target,voice,guild,channel = voice_fixture()
    state = bot.GuildState(voice=voice)
    state.radio.current = track()
    state.radio.token = 'first'
    client.state_for = lambda _:state
    interaction = SimpleNamespace(guild=guild,user=member,channel=channel,
        response=SimpleNamespace(defer=AsyncMock()),followup=SimpleNamespace(send=AsyncMock()))
    await state.lock.acquire()
    task = asyncio.create_task(client.dj_click(interaction,1,'skip','first'))
    await asyncio.sleep(0.02)
    state.radio.token = 'second'
    state.lock.release()
    await task
    voice.stop.assert_not_called()
    await client.close()


async def test_manual_arrival_during_radio_final_check_wins(client,monkeypatch):
    member,target,voice,guild,channel = voice_fixture()
    state = bot.GuildState(voice=voice)
    state.radio.enabled = True
    state.radio.channel = channel
    prepared_source = Mock()
    state.radio.prepared = {'info':track(),'source':prepared_source,'revision':0,
                            'at':time.monotonic(),'reason':'auto'}
    client.state_for = lambda _:state
    client.say = AsyncMock()
    client.dj_card = AsyncMock()
    client.dj_prefetch = Mock()
    started,release = asyncio.Event(),asyncio.Event()
    real_db = client.dj_db
    async def database(method,*args,**kwargs):
        if method == 'score':
            started.set()
            await release.wait()
            return 5
        return await real_db(method,*args,**kwargs)
    client.dj_db = database
    monkeypatch.setattr(bot,'extract',lambda query:track('manual',title='manual'))
    manual_source = Mock()
    monkeypatch.setattr(bot,'DiagnosticPCM',lambda *a,**k:manual_source)
    worker = asyncio.create_task(client.player(1,state))
    try:
        await asyncio.wait_for(started.wait(),3)
        request = asyncio.create_task(client.on_message(SimpleNamespace(id=1,author=member,
            guild=guild,channel=channel,content='поставь manual')))
        await until(lambda:state.manual_pending == 1)
        release.set()
        await request
        await until(lambda:voice.play.called)
        assert voice.play.call_args.args[0] is manual_source
        prepared_source.cleanup.assert_called_once()
    finally:
        worker.cancel()
        await asyncio.gather(worker,return_exceptions=True)
        await client.close()


async def test_cancelled_search_keeps_only_one_ytdlp_thread(client):
    started,release = threading.Event(),threading.Event()
    def blocked():
        started.set()
        assert release.wait(3)
        return 1
    first = asyncio.create_task(client.dj_io(blocked))
    assert await asyncio.to_thread(started.wait,3)
    first.cancel()
    await asyncio.gather(first,return_exceptions=True)
    second_function = Mock(return_value=2)
    second = asyncio.create_task(client.dj_io(second_function))
    await asyncio.sleep(0.03)
    second_function.assert_not_called()
    release.set()
    assert await asyncio.wait_for(second,3) == 2
    await client.close()


async def test_rating_gradually_changes_probability_not_only_block_threshold(client,monkeypatch):
    import random
    member,target,voice,guild,channel = voice_fixture()
    state = bot.GuildState(voice=voice)
    state.radio.enabled = True
    low, high = track('low',title='Low'),track('high',title='High')
    for n in range(4):
        await client.dj_db('rate',1,low,'normal',7+n,str(n),-1)
    assert await client.dj_db('score',1,'low','normal') == 1
    monkeypatch.setattr(dj,'search_radio',lambda _: [low,high])
    rng = random.Random(42)
    monkeypatch.setattr(dj.random,'choices',rng.choices)
    choices = []
    for _ in range(60):
        state.radio.candidates.clear()
        item = await client.dj_next(1,state)
        choices.append(item['candidate']['id'])
    assert choices.count('high') > 40
    assert choices.count('low') > 0
    await client.close()


async def test_next_listener_gets_their_own_candidate_pool(client,monkeypatch):
    member,target,voice,guild,channel = voice_fixture()
    target.members.append(SimpleNamespace(id=8,bot=False,display_name='Second'))
    state = bot.GuildState(voice=voice)
    state.radio.enabled = True
    await client.dj_db('request',1,1,7,'First artist')
    await client.dj_db('request',1,2,8,'Second artist')
    queries = []
    def search(query):
        queries.append(query)
        return [track('one',title='One'),track('two',title='Two')]
    monkeypatch.setattr(dj,'search_radio',search)
    await client.dj_next(1,state)
    await client.dj_next(1,state)
    assert 'First artist' in queries[0]
    assert 'Second artist' in queries[1]
    await client.close()


async def test_empty_first_search_immediately_expands_without_waiting(client,monkeypatch):
    member,target,voice,guild,channel = voice_fixture()
    state = bot.GuildState(voice=voice)
    state.radio.enabled = True
    state.radio.channel = channel
    client.say = AsyncMock()
    search = Mock(side_effect=[[track(duration=3600)], [track()]])
    monkeypatch.setattr(dj,'search_radio',search)
    item = await client.dj_next(1,state)
    assert item['candidate']['duration'] == 180
    assert search.call_count == 2
    assert state.radio.retry_after == 0
    client.say.assert_not_called()
    await client.close()


async def test_unplayable_search_is_bounded_and_reports_once(client,monkeypatch):
    member,target,voice,guild,channel = voice_fixture()
    state = bot.GuildState(voice=voice)
    state.radio.enabled = True
    state.radio.channel = channel
    state.radio.seed = 'Artist'
    client.say = AsyncMock()
    search = Mock(return_value=[track(duration=3600)])
    monkeypatch.setattr(dj,'search_radio',search)
    assert await client.dj_next(1,state) is None
    assert search.call_count == 3
    assert all('Artist' in call.args[0] for call in search.call_args_list)
    client.say.assert_awaited_once()
    assert state.radio.retry_after > time.monotonic()
    await client.close()


async def test_favorites_only_does_not_invent_unliked_tracks(client,monkeypatch):
    member,target,voice,guild,channel = voice_fixture()
    state = bot.GuildState(voice=voice)
    state.radio.enabled = True
    state.radio.channel = channel
    state.radio.seed = 'по лайкам'
    client.say = AsyncMock()
    search = Mock(side_effect=AssertionError('Favorites cannot silently become general radio'))
    monkeypatch.setattr(dj,'search_radio',search)
    assert await client.dj_next(1,state) is None
    assert 'коллекции' in client.say.await_args.args[1]
    search.assert_not_called()
    await client.close()


async def test_dj_status_deletes_previous_before_sending_new(client):
    old = SimpleNamespace(delete=AsyncMock())
    new = SimpleNamespace(delete=AsyncMock())
    async def send(text):
        old.delete.assert_awaited_once()
        return new
    channel = SimpleNamespace(id=dj.DJ_CHANNEL_ID,send=send)
    client.dj_status_message = old
    await client.say(channel,'new status')
    assert client.dj_status_message is new
    await client.close()


async def test_history_cleanup_deletes_only_own_messages_except_panel(client):
    client._connection.user = SimpleNamespace(id=777)
    await client.dj_db('panel',1,dj.DJ_CHANNEL_ID,1)
    panel = SimpleNamespace(id=1,author=SimpleNamespace(id=777),delete=AsyncMock())
    old = SimpleNamespace(id=2,author=SimpleNamespace(id=777),delete=AsyncMock())
    participant = SimpleNamespace(id=3,author=SimpleNamespace(id=7),delete=AsyncMock())
    another_bot = SimpleNamespace(id=4,author=SimpleNamespace(id=888),delete=AsyncMock())
    async def history(**kwargs):
        for message in [panel,old,participant,another_bot]:
            yield message
    channel = SimpleNamespace(guild=SimpleNamespace(id=1),history=history)
    await client.dj_clean_history(channel)
    old.delete.assert_awaited_once()
    for message in [panel,participant,another_bot]:
        message.delete.assert_not_called()
    await client.close()
