"""AIがプロジェクトのファイルを読み書きするためのツール。

編集はメモリ上の作業コピーにだけ行い、ディスクへの書き込みは呼び出し側が1回だけ行う。
"""

from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from backend.services.file_ops import (
    FileOperationError,
    get_existing_target_path,
    get_project_path,
    match_line_endings,
    read_file,
    validate_new_filename,
    validate_supported_file,
)
from backend.services.indexer import find_project_files

READ_MAX_LINES = 300
READ_MAX_CHARS = 8_000
READ_TOTAL_MAX_CHARS = 45_000
MATCH_PREVIEW_MAX = 3
MATCH_CONTEXT_LINES = 3
SEARCH_MAX_RESULTS = 30
SEARCH_MAX_LINE_CHARS = 200
EDIT_TOOL_NAMES = {"str_replace", "insert_lines", "create_file"}


class ToolError(Exception):
    pass


@dataclass
class FileState:
    action: Literal["create", "edit"]
    base_content: str
    base_hash: str | None
    lines: list[str]
    # AIが読んだ行。読んでいない箇所は編集させない。
    seen: list[bool]

    @property
    def text(self) -> str:
        return "\n".join(self.lines)


@dataclass(frozen=True)
class FileChange:
    action: Literal["create", "edit"]
    filename: str
    content: str
    base_content: str | None
    base_hash: str | None


@dataclass
class Workspace:
    project_folder: str
    files: dict[str, FileState] = field(default_factory=dict)
    changed_path: str | None = None
    read_chars: int = 0

    def project_file_paths(self) -> list[str]:
        root = Path(self.project_folder)
        scan = find_project_files(root)
        return [path.relative_to(root).as_posix() for path in scan.files]

    def load(self, path: str) -> FileState:
        if path in self.files:
            return self.files[path]
        content, file_hash = read_file(self.project_folder, path)
        lines = content.replace("\r\n", "\n").removesuffix("\n").split("\n")
        state = FileState(
            action="edit",
            base_content=content,
            base_hash=file_hash,
            lines=lines if content else [],
            seen=[False] * len(lines) if content else [],
        )
        self.files[path] = state
        return state

    def change(self) -> FileChange | None:
        if self.changed_path is None:
            return None
        state = self.files[self.changed_path]
        if state.action == "create":
            content = state.text + "\n" if state.lines else ""
            return FileChange("create", self.changed_path, content, None, None)
        text = state.text
        # load()で取り除いた終端の改行を戻す。末尾の空行を消さないため。
        if state.lines and state.base_content.endswith("\n"):
            text += "\n"
        content = match_line_endings(text, state.base_content)
        if content == state.base_content:
            return None
        return FileChange(
            "edit", self.changed_path, content, state.base_content, state.base_hash
        )


def number_lines(lines: list[str], start: int) -> str:
    return "\n".join(f"{start + index}\t{line}" for index, line in enumerate(lines))


def get_text_argument(arguments: dict[str, object], name: str) -> str:
    value = arguments.get(name)
    if not isinstance(value, str):
        raise ToolError(f"引数 {name} を文字列で指定してください")
    return value


def get_int_argument(
    arguments: dict[str, object], name: str, default: int | None = None
) -> int:
    value = arguments.get(name, default)
    if isinstance(value, str) and value.strip().isdigit():
        return int(value)
    if isinstance(value, bool) or not isinstance(value, int):
        raise ToolError(f"引数 {name} を整数で指定してください")
    return value


def list_files(workspace: Workspace, arguments: dict[str, object]) -> str:
    return "\n".join(workspace.project_file_paths()) or "ファイルはありません"


def search_file(workspace: Workspace, path: str, query: str) -> list[str]:
    state = workspace.files.get(path)
    if state is not None:
        lines = state.lines
    else:
        try:
            lines = read_file(workspace.project_folder, path)[0].splitlines()
        except (FileOperationError, OSError):
            return []
    return [
        f"{path}:{number}: {line[:SEARCH_MAX_LINE_CHARS]}"
        for number, line in enumerate(lines, start=1)
        if query in line.casefold()
    ]


def search_text(workspace: Workspace, arguments: dict[str, object]) -> str:
    query = get_text_argument(arguments, "query").casefold()
    if not query:
        raise ToolError("検索する語を指定してください")
    matches: list[str] = []
    for path in workspace.project_file_paths():
        matches.extend(search_file(workspace, path, query))
        if len(matches) >= SEARCH_MAX_RESULTS:
            break
    return "\n".join(matches[:SEARCH_MAX_RESULTS]) or "一致する行はありません"


def take_lines(lines: list[str]) -> list[str]:
    """文字数の上限に収まる範囲の行を返す。"""
    taken: list[str] = []
    size = 0
    for line in lines[:READ_MAX_LINES]:
        size += len(line) + 1
        if size > READ_MAX_CHARS:
            break
        taken.append(line)
    return taken


def read_lines(workspace: Workspace, arguments: dict[str, object]) -> str:
    state = workspace.load(get_text_argument(arguments, "path"))
    offset = max(get_int_argument(arguments, "offset", 1), 1)
    limit = max(get_int_argument(arguments, "limit", READ_MAX_LINES), 1)
    if not state.lines:
        return "（空のファイルです）"
    if offset > len(state.lines):
        raise ToolError(f"このファイルは{len(state.lines)}行です")
    lines = take_lines(state.lines[offset - 1 : offset - 1 + limit])
    if not lines:
        raise ToolError(f"{offset}行目が長すぎるため読み込めません")

    output = number_lines(lines, offset)
    if workspace.read_chars + len(output) > READ_TOTAL_MAX_CHARS:
        raise ToolError("一度の依頼で読める量の上限に達しました。これ以上は読めません")
    workspace.read_chars += len(output)
    end = offset - 1 + len(lines)
    state.seen[offset - 1 : end] = [True] * len(lines)
    if end < len(state.lines):
        output += f"\n（全{len(state.lines)}行。続きは offset={end + 1}）"
    return output


def get_editable_state(workspace: Workspace, path: str) -> FileState:
    if workspace.changed_path not in (None, path):
        raise ToolError(
            f"一度の依頼で変更できるファイルは1つです（{workspace.changed_path}）"
        )
    return workspace.load(path)


def reject_literal_newline(new_text: str, old_text: str = "") -> None:
    if "\\n" in new_text and "\n" not in new_text and "\\n" not in old_text:
        raise ToolError("改行は「\\n」という文字ではなく、実際の改行で指定してください")


def find_matches(text: str, old_text: str) -> list[int]:
    """一致する開始位置をすべて返す。str.countと違い、重なり合う一致も数える。"""
    starts: list[int] = []
    start = text.find(old_text) if old_text else -1
    while start != -1:
        starts.append(start)
        start = text.find(old_text, start + 1)
    return starts


def describe_matches(text: str, old_text: str, starts: list[int]) -> str:
    """一致した各箇所を前の行と一緒に示し、どこを直すか選べるようにする。"""
    lines = text.split("\n")
    found: list[str] = []
    for start in starts[:MATCH_PREVIEW_MAX]:
        first = text.count("\n", 0, start)
        last = first + old_text.removesuffix("\n").count("\n")
        excerpt = lines[max(first - MATCH_CONTEXT_LINES, 0) : last + 1]
        found.append(f"[{first + 1}行目]\n" + "\n".join(excerpt))
    return "\n".join(found)


def replace_text(workspace: Workspace, arguments: dict[str, object]) -> str:
    path = get_text_argument(arguments, "path")
    old_text = get_text_argument(arguments, "old_str").replace("\r\n", "\n")
    new_text = get_text_argument(arguments, "new_str").replace("\r\n", "\n")
    state = get_editable_state(workspace, path)
    reject_literal_newline(new_text, old_text)
    text = state.text
    starts = find_matches(text, old_text)
    if not starts:
        raise ToolError(
            "old_str が見つかりません。行番号を除いた原文を指定してください"
        )
    if len(starts) > 1:
        raise ToolError(
            f"{len(starts)}か所に一致するため置き換えていません。変更したい箇所の前の行から"
            "含めた old_str と new_str で、もう一度呼んでください。\n"
            f"{describe_matches(text, old_text, starts)}"
        )

    start = starts[0]
    first = text.count("\n", 0, start)
    last = first + old_text.removesuffix("\n").count("\n")
    if not all(state.seen[first : last + 1]):
        raise ToolError("先に read_file で該当箇所を読んでください")
    updated = (text[:start] + new_text + text[start + len(old_text) :]).split("\n")
    added = len(updated) - (len(state.lines) - (last - first + 1))
    state.seen[first : last + 1] = [True] * added
    state.lines = updated
    workspace.changed_path = path
    return "置き換えました"


def insert_lines(workspace: Workspace, arguments: dict[str, object]) -> str:
    path = get_text_argument(arguments, "path")
    after_line = get_int_argument(arguments, "after_line")
    text = get_text_argument(arguments, "text").replace("\r\n", "\n")
    state = get_editable_state(workspace, path)
    reject_literal_newline(text)
    if not 0 <= after_line <= len(state.lines):
        raise ToolError(f"after_line は0から{len(state.lines)}で指定してください")
    if state.lines and not state.seen[max(after_line - 1, 0)]:
        raise ToolError("先に read_file で挿入位置の前後を読んでください")

    added = text.removesuffix("\n").split("\n")
    state.lines[after_line:after_line] = added
    state.seen[after_line:after_line] = [True] * len(added)
    workspace.changed_path = path
    return f"{after_line}行目の後に{len(added)}行を追加しました"


def create_file(workspace: Workspace, arguments: dict[str, object]) -> str:
    filename = get_text_argument(arguments, "filename")
    content = get_text_argument(arguments, "content").replace("\r\n", "\n")
    validate_new_filename(filename)
    target_path = get_project_path(workspace.project_folder) / filename
    validate_supported_file(target_path)
    reject_literal_newline(content)
    if workspace.changed_path is not None:
        raise ToolError("一度の依頼で変更できるファイルは1つです")
    if target_path.exists():
        raise ToolError("同名のファイルがすでに存在します。編集してください")

    lines = content.removesuffix("\n").split("\n") if content else []
    workspace.files[filename] = FileState(
        "create", "", None, lines, [True] * len(lines)
    )
    workspace.changed_path = filename
    return "作成する内容を受け付けました"


def preload_file(workspace: Workspace, path: str) -> str:
    """全文をAIに最初から渡し、読み済みにする。"""
    get_existing_target_path(get_project_path(workspace.project_folder), path)
    state = workspace.load(path)
    state.seen = [True] * len(state.lines)
    return number_lines(state.lines, 1)


TOOL_HANDLERS = {
    "list_files": list_files,
    "search_text": search_text,
    "read_file": read_lines,
    "str_replace": replace_text,
    "insert_lines": insert_lines,
    "create_file": create_file,
}


def define_tool(
    name: str,
    description: str,
    properties: dict[str, str],
    required: list[str],
) -> dict[str, object]:
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": {
                "type": "object",
                "properties": {
                    key: {"type": value} for key, value in properties.items()
                },
                "required": required,
            },
        },
    }


TOOL_DEFINITIONS = [
    define_tool("list_files", "プロジェクト内のファイル一覧を返す", {}, []),
    define_tool(
        "search_text",
        "キーワードを含む行を、ファイル名と行番号つきで返す",
        {"query": "string"},
        ["query"],
    ),
    define_tool(
        "read_file",
        "ファイルを行番号つきで読む。長いファイルは offset（開始行）で続きを読む",
        {"path": "string", "offset": "integer", "limit": "integer"},
        ["path"],
    ),
    define_tool(
        "str_replace",
        "old_str に完全一致する1か所を new_str に置き換える。行番号は含めない。"
        "行の追加には insert_lines を使う",
        {"path": "string", "old_str": "string", "new_str": "string"},
        ["path", "old_str", "new_str"],
    ),
    define_tool(
        "insert_lines",
        "after_line 行目の直後に行を追加する（0は先頭）。既存の行は変わらない",
        {"path": "string", "after_line": "integer", "text": "string"},
        ["path", "after_line", "text"],
    ),
    define_tool(
        "create_file",
        "プロジェクトフォルダ直下に .md か .txt の新しいファイルを作る",
        {"filename": "string", "content": "string"},
        ["filename", "content"],
    ),
]


def execute_tool(
    workspace: Workspace, name: str, arguments: dict[str, object]
) -> tuple[bool, str]:
    """ツールを実行し、(成功したか, AIに返す結果)を返す。"""
    handler = TOOL_HANDLERS.get(name)
    if handler is None:
        return False, f"失敗: {name} というツールはありません"
    try:
        return True, handler(workspace, arguments)
    except (ToolError, FileOperationError) as exc:
        return False, f"失敗: {exc}"
    except (OSError, ValueError):
        return False, "失敗: ファイルを扱えませんでした"
