import os
from pathlib import Path
from tempfile import NamedTemporaryFile

from cryptography.fernet import Fernet


KEY_PATH = Path(__file__).resolve().parent.parent / ".jellytrack-credentials-key"


def ensure_local_key(path=KEY_PATH):
    if os.environ.get("JELLYTRACK_CREDENTIALS_KEY") or path.exists():
        return

    # Временный файл имеет права 0600. Публикуем сразу целый ключ и не заменяем
    # файл, если другой запуск успел создать его первым.
    # The temporary file has mode 0600. Publish the complete key atomically and leave
    # the existing file in place if another process creates it first.
    with NamedTemporaryFile(dir=path.parent) as temporary:
        temporary.write(Fernet.generate_key())
        temporary.flush()
        try:
            os.link(temporary.name, path)
        except FileExistsError:
            pass


if __name__ == "__main__":
    ensure_local_key()
