"""Create a private, local Compose password; never overwrite an existing one."""
import os
from pathlib import Path
import secrets

def initialize(path: Path) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write("SANTA_DB_PASSWORD=" + secrets.token_hex(32) + "\n")

if __name__ == "__main__":
    path = Path(__file__).resolve().with_name(".env")
    try:
        initialize(path)
        print("Created private deployment/.env")
    except FileExistsError:
        print("Existing deployment/.env preserved; do not rotate while database exists.")
