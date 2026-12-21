import ast
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import HTTPException

from app.api.v1.endpoints import media

ENDPOINTS_DIR = Path(__file__).resolve().parents[1] / "app" / "api" / "v1" / "endpoints"
HTTP_METHODS = {"get", "post", "put", "patch", "delete"}
SNIFF_HELPERS = {"sniff_mime", "sniff_live_chat_mime", "_sniff_image_mime"}


def _is_route_handler(node: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    for decorator in node.decorator_list:
        if (
            isinstance(decorator, ast.Call)
            and isinstance(decorator.func, ast.Attribute)
            and isinstance(decorator.func.value, ast.Name)
            and decorator.func.value.id == "router"
            and decorator.func.attr in HTTP_METHODS
        ):
            return True
    return False


def _upload_param_names(node: ast.FunctionDef | ast.AsyncFunctionDef) -> set[str]:
    names: set[str] = set()
    for arg in node.args.args + node.args.kwonlyargs:
        ann = arg.annotation
        if isinstance(ann, ast.Name) and ann.id == "UploadFile":
            names.add(arg.arg)
        elif isinstance(ann, ast.Attribute) and ann.attr == "UploadFile":
            names.add(arg.arg)
    return names


def _collect_calls(
    node: ast.FunctionDef | ast.AsyncFunctionDef,
    module_funcs: dict[str, ast.FunctionDef | ast.AsyncFunctionDef],
    upload_params: set[str],
    visited: set[str] | None = None,
) -> tuple[set[str], list[str], list[str]]:
    seen = visited if visited is not None else set()
    if node.name in seen:
        return set(), [], []
    seen.add(node.name)

    callees: set[str] = set()
    raw_reads: list[str] = []
    raw_content_types: list[str] = []

    for sub in ast.walk(node):
        if isinstance(sub, ast.Call):
            if isinstance(sub.func, ast.Name):
                callees.add(sub.func.id)
                if sub.func.id in module_funcs:
                    sub_callees, sub_reads, sub_cts = _collect_calls(
                        module_funcs[sub.func.id], module_funcs, upload_params, seen
                    )
                    callees |= sub_callees
                    raw_reads.extend(sub_reads)
                    raw_content_types.extend(sub_cts)
            elif (
                isinstance(sub.func, ast.Attribute)
                and sub.func.attr == "read"
                and isinstance(sub.func.value, ast.Name)
                and sub.func.value.id in upload_params
            ):
                raw_reads.append(f"{node.name}:{sub.lineno}")

            for kw in sub.keywords:
                if (
                    kw.arg == "content_type"
                    and isinstance(kw.value, ast.Attribute)
                    and kw.value.attr == "content_type"
                    and isinstance(kw.value.value, ast.Name)
                    and kw.value.value.id in upload_params
                ):
                    raw_content_types.append(f"{node.name}:{kw.value.lineno}")

    return callees, raw_reads, raw_content_types


def test_all_upload_file_endpoints_use_bounded_upload_and_mime_sniff():
    inspected: list[str] = []
    failures: list[str] = []

    for path in sorted(ENDPOINTS_DIR.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        module_funcs = {
            n.name: n
            for n in tree.body
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
        }
        for func in module_funcs.values():
            if not _is_route_handler(func):
                continue
            upload_params = _upload_param_names(func)
            if not upload_params:
                continue
            label = f"{path.name}:{func.name}"
            inspected.append(label)
            callees, raw_reads, raw_content_types = _collect_calls(
                func, module_funcs, upload_params
            )
            if "read_bounded_upload" not in callees:
                failures.append(f"{label} missing read_bounded_upload")
            if not (callees & SNIFF_HELPERS):
                failures.append(f"{label} missing mime_sniff helper")
            if raw_reads:
                failures.append(f"{label} calls raw .read(): {raw_reads}")
            if raw_content_types:
                failures.append(
                    f"{label} passes raw content_type: {raw_content_types}"
                )

    assert len(inspected) >= 6, f"Expected >=6 UploadFile routes, got {inspected}"
    assert not failures, "\n".join(failures)


@pytest.mark.parametrize(
    ("stored", "presented", "expected"),
    [
        ("", "", False),
        (None, None, False),
        ("", "tok", False),
        ("tok", "", False),
        (None, "tok", False),
        ("tok", None, False),
        ("tok-a", "tok-b", False),
        ("tok-a", "tok-a", True),
    ],
)
def test_check_private_token_denies_empty_and_mismatch(stored, presented, expected):
    assert media.check_private_token(stored, presented) is expected


@pytest.mark.asyncio
@pytest.mark.parametrize("stored_token", [None, "", "secret-tok"])
async def test_private_media_denies_missing_or_wrong_token(stored_token):
    row = SimpleNamespace(
        id=uuid4(),
        filename="secret.pdf",
        mime_type="application/pdf",
        data=b"%PDF-1.4 body",
        size_bytes=13,
        is_public=False,
        public_token=stored_token,
    )
    db = AsyncMock()

    async def _execute(_stmt):
        class _Res:
            def scalar_one_or_none(self_inner):
                return row

        return _Res()

    db.execute = _execute

    for bad_token in (None, "", "wrong"):
        with pytest.raises(HTTPException) as exc:
            await media.get_media(row.id, db=db, token=bad_token)
        assert exc.value.status_code == 403

    if stored_token:
        resp = await media.get_media(row.id, db=db, token=stored_token)
        assert resp.headers["x-content-type-options"] == "nosniff"
