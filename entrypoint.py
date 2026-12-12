"""Make the persistent SQLite directory writable, then drop privileges before login."""
import os
import sys
from pathlib import Path


def main():
    if hasattr(os, 'geteuid') and os.geteuid() == 0:
        import pwd
        account = pwd.getpwnam('bot')
        os.environ['HOME'] = account.pw_dir
        os.environ['XDG_CACHE_HOME'] = str(Path(account.pw_dir) / '.cache')
        database = Path(os.getenv('DJ_DATA_PATH', '/app/data/dj.sqlite3'))
        database.parent.mkdir(parents=True, exist_ok=True)
        # A mounted data directory can mask ownership set during Docker build.
        # Only the selected database and its SQLite sidecars need write access.
        for path in (database.parent, database, Path(str(database) + '-wal'), Path(str(database) + '-shm')):
            if path.exists():
                os.chown(path, account.pw_uid, account.pw_gid)
        os.setgroups([])
        os.setgid(account.pw_gid)
        os.setuid(account.pw_uid)
    os.execv(sys.executable, [sys.executable, '-u', str(Path(__file__).with_name('bot.py'))])


if __name__ == '__main__':
    main()
