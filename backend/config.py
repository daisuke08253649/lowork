import os
from pathlib import Path
from urllib.parse import urlparse

from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parent.parent
load_dotenv(PROJECT_ROOT / ".env")

OLLAMA_TIMEOUT_SECONDS = float(os.environ.get("OLLAMA_TIMEOUT_SECONDS", "5"))
SQLITE_URL_PREFIX = "sqlite+aiosqlite:///"
LOCAL_OLLAMA_HOSTS = {"127.0.0.1", "::1", "localhost"}
ALLOWED_API_HOSTS = ["127.0.0.1", "localhost"]
PRODUCTION_ORIGINS = ["tauri://localhost", "http://tauri.localhost"]
DEV_ORIGIN = "http://localhost:1420"
# 開発用のViteサーバーのオリジンは、開発時（Tauriのデバッグビルド、または手動起動で
# LOWORK_ALLOW_DEV_ORIGIN=1を付けたとき）だけ許可する。本番で同じポートの別ページから
# APIを使われないようにするため、.envには書かない。
ALLOWED_ORIGINS = PRODUCTION_ORIGINS + (
    [DEV_ORIGIN] if os.environ.get("LOWORK_ALLOW_DEV_ORIGIN") == "1" else []
)
OLLAMA_EMBEDDING_MODEL = os.environ.get("OLLAMA_EMBEDDING_MODEL", "nomic-embed-text")


# 全ての/api/chatで同じ値を使い、モデルの再読み込みを防ぐ。長い入力のときだけ大きい値にする。
OLLAMA_NUM_CTX = 32_768
OLLAMA_LARGE_NUM_CTX = 65_536


def get_ollama_base_url() -> str:
    configured_url = os.environ.get("OLLAMA_BASE_URL", "http://127.0.0.1:11434")
    parsed_url = urlparse(configured_url)
    if parsed_url.scheme != "http" or parsed_url.hostname not in LOCAL_OLLAMA_HOSTS:
        raise ValueError("OLLAMA_BASE_URLにはローカルのhttp URLを指定してください")
    return configured_url.rstrip("/")


def get_database_url() -> str:
    configured_url = os.environ.get(
        "DATABASE_URL", "sqlite+aiosqlite:///backend/data/chat.db"
    )
    if not configured_url.startswith(SQLITE_URL_PREFIX):
        return configured_url

    database_path = Path(configured_url.removeprefix(SQLITE_URL_PREFIX))
    if not database_path.is_absolute():
        database_path = PROJECT_ROOT / database_path
    return f"{SQLITE_URL_PREFIX}{database_path.resolve()}"


def get_chroma_db_path() -> Path:
    configured_path = Path(os.environ.get("CHROMA_DB_PATH", "backend/data/chroma_db"))
    if not configured_path.is_absolute():
        configured_path = PROJECT_ROOT / configured_path
    return configured_path.resolve()


def get_file_backup_path() -> Path:
    configured_path = Path(
        os.environ.get("FILE_BACKUP_PATH", "backend/data/file_backups")
    )
    if not configured_path.is_absolute():
        configured_path = PROJECT_ROOT / configured_path
    return configured_path.resolve()


DATABASE_URL = get_database_url()
OLLAMA_BASE_URL = get_ollama_base_url()
CHROMA_DB_PATH = get_chroma_db_path()
FILE_BACKUP_PATH = get_file_backup_path()
