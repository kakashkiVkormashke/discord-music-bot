import asyncio
import threading
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
import bot
import dj
import stations
from test_dj import client, voice_fixture, track, until
from test_radio_audio import PCM


@pytest.mark.parametrize('slug',list(stations.STATIONS))
def test_station_alias_and_exact_stream_parser(slug):
    assert stations.station_alias(f'https://djmolotoff.com/radio/{slug}/') == slug
    parser = stations.StationParser(slug)
    parser.feed(f'<button data-code="other" data-stream="https://a.hostingradio.ru/wrong"></button>'
                f'<button data-code="{slug}" data-stream="https://a.hostingradio.ru/correct"></button>')
    assert parser.stream.endswith('/correct')


def test_station_fallback_and_cache(monkeypatch):
    monkeypatch.setattr(stations,'_CACHE',{})
    request = Mock(side_effect=OSError('offline'))
    monkeypatch.setattr(stations.urllib.request,'urlopen',request)
    assert stations.station_info('record')['url'] == stations.STATIONS['record'][1]
    assert stations.station_info('record')['is_live']
    request.assert_called_once()


async def test_station_menu_has_all_four_choices(client):
    view = dj.Controls(client,1)
    selector = next(x for x in view.children if getattr(x,'custom_id','').endswith(':station'))
    assert {option.value for option in selector.options} == set(stations.STATIONS)
    view.stop()
    await client.close()


async def test_collection_duplicate_feedback_and_multi_mode(client):
    assert await client.dj_db('tag',1,track(),'normal') is True
    assert await client.dj_db('tag',1,track(),'normal') is False
    assert await client.dj_db('tag',1,track(),'night') is True
    await client.close()


async def test_card_replaces_old_card_before_posting(client):
    member,target,voice,guild,channel = voice_fixture()
    old = SimpleNamespace(delete=AsyncMock())
    status = SimpleNamespace(delete=AsyncMock())
    new = SimpleNamespace(delete=AsyncMock())
    state = bot.GuildState(voice=voice)
    state.radio.card = old
    client.dj_status_message = status
    async def send(**kwargs):
        old.delete.assert_awaited_once()
        status.delete.assert_awaited_once()
        return new
    channel.send = send
    client.get_channel = lambda _:channel
    await client.dj_card(1,state,track(),False,'manual')
    assert state.radio.card is new
    await client.close()


async def test_empty_favorites_preserve_current_playback(client):
    member,target,voice,guild,channel = voice_fixture()
    state = bot.GuildState(voice=voice)
    result = await client.dj_action(guild,member,channel,state,'radio','по моим лайкам')
    assert 'пока нет' in result
    assert not state.radio.enabled
    voice.stop.assert_not_called()
    await client.close()


async def test_personal_response_replaces_previous_only_for_same_user(client):
    first=SimpleNamespace(delete=AsyncMock())
    second=SimpleNamespace(delete=AsyncMock())
    interaction=SimpleNamespace(user=SimpleNamespace(id=7),followup=SimpleNamespace(send=AsyncMock(side_effect=[first,second])))
    await client.dj_reply(interaction,'first')
    await client.dj_reply(interaction,'second')
    first.delete.assert_awaited_once()
    second.delete.assert_not_called()
    assert client.dj_ephemeral[7] is second
    await client.close()


async def test_switching_modes_and_stations_is_exclusive(client):
    member,target,voice,guild,channel=voice_fixture()
    state=bot.GuildState(voice=voice)
    for action,value in [('mode','night'),('station','record'),('station','radio-shanson'),('mode','gaming')]:
        old=Mock()
        state.radio.prepared={'source':old}
        await client.dj_action(guild,member,channel,state,action,value)
        old.cleanup.assert_called_once()
        assert state.radio.prepared is None
        assert state.radio.enabled == (action=='mode')
        assert state.radio.station == (value if action=='station' else None)
    voice.play.assert_not_called()
    await client.close()


async def test_vote_cannot_be_added_again_in_another_play(client):
    info=track()
    assert await client.dj_db('rate',1,info,'normal',7,'first',1)==6
    assert await client.dj_db('rate',1,info,'normal',7,'second',1)==6
    assert await client.dj_db('rate',1,info,'normal',8,'third',1)==7
    assert await client.dj_db('rate',1,info,'normal',7,'fourth',-1)==5
    await client.close()


async def test_personal_likes_exclude_other_peoples_mode_tags(client):
    await client.dj_db('tag',1,track(),'normal')
    assert not await client.dj_db('seeds',1,7,'normal',include_tags=False)
    await client.close()


def test_old_per_play_votes_are_migrated(tmp_path):
    import sqlite3
    from dj_store import DJStore
    path=tmp_path/'old.sqlite3'
    store=DJStore(path)
    store.close()
    with sqlite3.connect(path) as old:
        old.execute('DROP INDEX one_person_vote')
        old.executemany('INSERT INTO votes VALUES(?,?,?,?,?,?)',[
            (1,'song','normal',7,'first',1),(1,'song','normal',7,'second',1),
            (1,'song','normal',8,'third',1)])
    store=DJStore(path)
    assert store.score(1,'song','normal')==7
    store.close()


async def test_live_station_manual_queue_then_station_resumes(client,monkeypatch):
    member,target,voice,guild,channel = voice_fixture()
    state = bot.GuildState(voice=voice)
    state.radio.station, state.radio.channel = 'record',channel
    client.state_for = lambda _:state
    client.dj_card = AsyncMock()
    client.say = AsyncMock()
    monkeypatch.setattr(bot,'station_info',lambda _:dict(track('station',duration=None,title='Station'),station='record'))
    monkeypatch.setattr(bot,'extract',lambda query:track('manual',title='Manual',duration=10000))
    monkeypatch.setattr(bot,'DiagnosticPCM',lambda url,**kwargs:Mock())
    callbacks=[]
    voice.play.side_effect=lambda source,after:callbacks.append(after)
    voice.stop.side_effect=lambda: callbacks[-1](None) if callbacks else None
    worker=asyncio.create_task(client.player(1,state))
    try:
        await until(lambda:len(callbacks)==1)
        outsider=SimpleNamespace(bot=False,id=9,voice=None)
        await client.on_message(SimpleNamespace(id=1,author=outsider,guild=guild,channel=channel,content='поставь bad'))
        voice.stop.assert_not_called()
        await client.on_message(SimpleNamespace(id=2,author=member,guild=guild,channel=channel,content='поставь manual'))
        await until(lambda:len(callbacks)==2)
        assert state.current=='Manual'
        callbacks[1](None)
        await until(lambda:len(callbacks)==3)
        assert state.current=='Station'
        assert state.queue.empty()
    finally:
        worker.cancel()
        await asyncio.gather(worker,return_exceptions=True)
        await client.close()


@pytest.mark.parametrize('manual',[False,True])
async def test_crossfade_two_tracks_one_physical_player(client,monkeypatch,manual):
    member,target,voice,guild,channel = voice_fixture()
    state=bot.GuildState(voice=voice)
    state.radio.enabled=True
    state.radio.channel=channel
    def item(key,value):
        return {'info':track(key,title=key,duration=7),'source':PCM(value,350),
                'at':time.monotonic(),'revision':0,'reason':'test'}
    state.radio.prepared=item('first',1000)
    next_item=item('second',3000)
    def prefetch(*args):
        if state.current=='first' and not state.radio.prepared:
            state.radio.prepared=next_item
    client.dj_prefetch=prefetch
    client.dj_card=AsyncMock()
    client.say=AsyncMock()
    client.state_for=lambda _:state
    monkeypatch.setattr(bot,'extract',lambda _:track('manual',title='manual',duration=10000))
    monkeypatch.setattr(bot,'DiagnosticPCM',lambda *a,**k:PCM(5000,40))
    ended=threading.Event()
    threads=[]
    def play(source,after):
        def consume():
            error=None
            try:
                while source.read():
                    time.sleep(0.001)
            except Exception as exc:
                error=exc
            finally:
                after(error)
                source.cleanup()
                ended.set()
        thread=threading.Thread(target=consume)
        threads.append(thread)
        thread.start()
    voice.play.side_effect=play
    worker=asyncio.create_task(client.player(1,state))
    try:
        if manual:
            await until(lambda:state.radio.mixer and state.radio.mixer.next_item is not None)
            await client.on_message(SimpleNamespace(id=12,author=member,guild=guild,channel=channel,content='поставь manual'))
        await until(lambda:client.dj_card.await_count==2)
        assert voice.play.call_count == (2 if manual else 1)
        assert await asyncio.to_thread(ended.wait,3)
        assert [x.args[2]['title'] for x in client.dj_card.await_args_list]==['first','manual' if manual else 'second']
    finally:
        worker.cancel()
        await asyncio.gather(worker,return_exceptions=True)
        for thread in threads:
            await asyncio.to_thread(thread.join,3)
        await client.close()
