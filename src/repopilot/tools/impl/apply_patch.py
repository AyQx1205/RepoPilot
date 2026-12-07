"""apply_patch 工具：应用代码修改。

**这是本项目最关键的工具**，设计要点全部来自实证数据：

1. **精确锚点匹配 + 唯一性校验**（OpenHands `str_replace` 与 SWE-agent
   `edit` 的共识）：锚点未命中或多重命中一律拒绝，**不静默错改**。

2. **写入前语法校验，失败即 revert**（SWE-agent 论文：无 linting 得分
   从 18.0% 降到 15.0%）。用 ``ast.parse`` 校验 Python 文件。

3. **失败时回显三段**：错误类型 + 拟应用内容 + 原文相关窗口。
   论文明确「三者缺一都会恶化」。

4. **工具层硬拦截测试文件**（不依赖 prompt 约束）。SWE-agent 只靠 prompt
   软约束，本项目必须做硬拦截——对应项目要求「不允许通过删除测试或降低
   检查标准解决问题」。

5. **幂等键防重复应用**：模型可能重复提交同一补丁。

6. **失败率是一等观测指标**：论文显示 51.7% 实例至少一次失败编辑，
   且失败一次后成功率从 90.5% 降至 57.2%。本工具记录每次尝试的
   ``attempt_index``，供 Phase 6 统计首次成功率。
"""

from __future__ import annotations

import ast
import hashlib
from typing import ClassVar

from pydantic import BaseModel, Field

from repopilot.domain.types import ToolPermission
from repopilot.exceptions import BusinessError
from repopilot.logging import get_logger
from repopilot.tools.base import Tool, ToolContext, ToolInputBase
from repopilot.workspace.path_guard import PathGuard, is_test_path

__all__ = ["ApplyPatchTool"]

logger = get_logger(__name__)

# 需要语法校验的扩展名 → 校验方式
_PYTHON_EXTENSIONS = frozenset({".py", ".pyi"})


class ApplyPatchInput(ToolInputBase):
    """apply_patch 输入。

    **锚点设计**：``old_content`` 必须是文件中**精确且唯一**出现的片段。
    建议包含足够上下文（3-5 行）以保证唯一性。
    """

    path: str = Field(
        min_length=1,
        max_length=500,
        description="要修改的文件路径（相对仓库根）。必须是已存在的生产代码文件。",
    )
    old_content: str = Field(
        min_length=1,
        max_length=20_000,
        description="要被替换的原文片段。必须精确匹配（含缩进）且在文件中只出现一次。"
        "建议包含 3-5 行上下文以保证唯一性。",
    )
    new_content: str = Field(
        max_length=20_000,
        description="替换后的新内容。空字符串表示删除该片段（不推荐）。",
    )
    idempotency_key: str | None = Field(
        default=None,
        max_length=100,
        description="幂等键。同一 key 重复提交不会重复应用。"
        "建议用 `文件:描述` 形式，如 'login:fix-error-message'。",
    )
    allow_test_file: bool = Field(
        default=False,
        description="是否允许修改测试文件。默认 false——"
        "不允许通过修改测试来让测试通过。仅在确有必要时显式开启。",
    )


class ApplyPatchOutput(BaseModel):
    """apply_patch 输出。"""

    model_config = {"frozen": True, "extra": "forbid"}

    path: str
    applied: bool
    lines_changed: int = Field(ge=0)
    old_line_start: int = Field(ge=0, description="被替换片段的起始行号")
    old_line_end: int = Field(ge=0)
    syntax_validated: bool = Field(description="是否做了语法校验")
    idempotent_hit: bool = Field(default=False, description="是否命中幂等键（未重复应用）")
    attempt_index: int = Field(ge=1, description="该文件第几次补丁尝试（用于统计首次成功率）")


class ApplyPatchTool(Tool[ApplyPatchInput, ApplyPatchOutput]):
    """应用代码修改。

    **何时用**：已确认问题根因，需要修改生产代码时（仅 ``fix`` 阶段可用）。
    **何时不用**：还没定位清楚时不要用——先用 ``search_code`` / ``read_file``。
    """

    name: ClassVar[str] = "apply_patch"
    description: ClassVar[str] = (
        "修改代码文件。用 old_content（必须精确且唯一匹配）替换为 new_content。"
        "写入前会做 Python 语法校验，语法错误会被拒绝并恢复原文。"
        "**禁止修改测试文件**（除非显式设置 allow_test_file=true）——"
        "不允许通过改测试让测试通过。锚点未命中或出现多次会明确失败，"
        "此时请用 read_file 确认当前内容后重试。"
    )
    permission: ClassVar[ToolPermission] = ToolPermission.L1_REVERSIBLE_WRITE
    input_model: ClassVar[type[BaseModel]] = ApplyPatchInput
    output_model: ClassVar[type[BaseModel]] = ApplyPatchOutput

    # 语法校验失败时回显的原文窗口行数
    _CONTEXT_WINDOW_LINES: ClassVar[int] = 15

    def __init__(self) -> None:
        # 幂等键集合与尝试计数（按任务隔离由 ctx.task_id 区分）
        self._applied_keys: dict[str, set[str]] = {}
        self._attempt_counts: dict[str, dict[str, int]] = {}

    async def _execute(self, validated: ApplyPatchInput, ctx: ToolContext) -> ApplyPatchOutput:
        task_id = ctx.task_id
        path = validated.path

        # ---- 1. 测试文件硬拦截（工具层，不依赖 prompt）----
        if is_test_path(path) and not validated.allow_test_file:
            raise BusinessError(
                f"禁止修改测试文件：{path}",
                code="test_file_forbidden",
                details={"path": path, "is_test": True},
                hint=(
                    "不允许通过修改测试来让测试通过——必须修改生产代码。"
                    "若确有必要修改测试（如测试本身有 bug），"
                    "请显式设置 allow_test_file=true 并说明理由。"
                ),
            )

        # ---- 2. 路径校验（用禁止测试文件的 guard 双重保险）----
        guard = PathGuard(ctx.workspace.root, allow_test_files=validated.allow_test_file)
        abs_path = guard.resolve(path)

        # ---- 3. 幂等键检查 ----
        attempt_index = self._next_attempt(task_id, path)
        if validated.idempotency_key:
            keys = self._applied_keys.setdefault(task_id, set())
            full_key = f"{path}::{validated.idempotency_key}"
            if full_key in keys:
                logger.info("patch_idempotent_hit", path=path, key=validated.idempotency_key)
                return ApplyPatchOutput(
                    path=path,
                    applied=False,
                    lines_changed=0,
                    old_line_start=0,
                    old_line_end=0,
                    syntax_validated=False,
                    idempotent_hit=True,
                    attempt_index=attempt_index,
                )

        # ---- 4. 读取原文 ----
        if not abs_path.exists():
            raise BusinessError(
                f"文件不存在：{path}",
                code="file_not_found",
                details={"path": path},
                hint="apply_patch 只能修改已存在的文件。确认路径，或用 list_files 查找。",
            )
        try:
            original = abs_path.read_text(encoding="utf-8")
        except UnicodeDecodeError as exc:
            raise BusinessError(
                f"文件不是 UTF-8 文本：{path}",
                code="non_utf8_file",
                details={"path": path},
                hint="apply_patch 只支持文本文件",
            ) from exc

        # ---- 5. 锚点唯一性校验 ----
        occurrences = original.count(validated.old_content)
        if occurrences == 0:
            raise BusinessError(
                self._anchor_not_found_message(path, validated.old_content, original),
                code="anchor_not_found",
                details={
                    "path": path,
                    "occurrences": 0,
                    "old_content_preview": validated.old_content[:200],
                },
                hint=(
                    "锚点未命中。用 read_file 读取该文件的**当前**内容，"
                    "确认缩进与空行完全一致后重试。"
                    "注意：文件可能已被之前的补丁修改。"
                ),
            )
        if occurrences > 1:
            raise BusinessError(
                f"锚点在文件中出现 {occurrences} 次，无法确定替换位置：{path}",
                code="anchor_not_unique",
                details={"path": path, "occurrences": occurrences},
                hint=(
                    f"锚点出现 {occurrences} 次。请在 old_content 中加入更多上下文行"
                    "（建议包含前后各 2-3 行），使其在文件中唯一。"
                ),
            )

        # ---- 6. 计算新内容与行号 ----
        start_idx = original.index(validated.old_content)
        new_full = original.replace(validated.old_content, validated.new_content, 1)
        old_line_start = original[:start_idx].count("\n") + 1
        old_line_end = old_line_start + validated.old_content.count("\n")
        lines_changed = (
            abs(validated.new_content.count("\n") - validated.old_content.count("\n")) + 1
        )

        # ---- 7. 语法校验（失败即 revert）----
        syntax_validated = False
        if abs_path.suffix.lower() in _PYTHON_EXTENSIONS:
            try:
                ast.parse(new_full, filename=path)
            except SyntaxError as exc:
                raise BusinessError(
                    self._syntax_error_message(path, exc, validated, original),
                    code="syntax_error",
                    details={
                        "path": path,
                        "lineno": exc.lineno,
                        "offset": exc.offset,
                        "text": (exc.text or "")[:200],
                        "msg": exc.msg,
                    },
                    hint=(
                        "补丁会导致 Python 语法错误，**原文件未被修改**。"
                        "检查 new_content 的括号、缩进与引号是否配对。"
                    ),
                ) from exc
            syntax_validated = True

        # ---- 8. 原子写入 ----
        ctx.workspace.write_file(path, new_full)

        # ---- 8.5 通知持久化层（Phase 3）----
        # 回调而非直接依赖 infra——tools 层不得依赖上层/基础设施。
        # Worker 注入 DbEventRecorder.buffer_patch，使补丁行与事件同事务落库。
        patch_sink = ctx.extra.get("patch_sink")
        if callable(patch_sink):
            patch_sink(
                {
                    "path": path,
                    "status": "applied",
                    "change_type": "modify",
                    "hunk_count": 1,
                    "added_lines": max(0, lines_changed - 1),
                    "removed_lines": 1,
                    "diff_text": f"--- a/{path}\n+++ b/{path}\n-{validated.old_content}\n+{validated.new_content}",
                }
            )

        # ---- 9. 记录幂等键 ----
        if validated.idempotency_key:
            self._applied_keys.setdefault(task_id, set()).add(
                f"{path}::{validated.idempotency_key}"
            )

        logger.info(
            "patch_applied",
            path=path,
            lines_changed=lines_changed,
            syntax_validated=syntax_validated,
            attempt=attempt_index,
        )
        return ApplyPatchOutput(
            path=path,
            applied=True,
            lines_changed=lines_changed,
            old_line_start=old_line_start,
            old_line_end=old_line_end,
            syntax_validated=syntax_validated,
            idempotent_hit=False,
            attempt_index=attempt_index,
        )

    # ------------------------------------------------------------ 辅助
    def _next_attempt(self, task_id: str, path: str) -> int:
        counts = self._attempt_counts.setdefault(task_id, {})
        counts[path] = counts.get(path, 0) + 1
        return counts[path]

    def reset_task(self, task_id: str) -> None:
        """清理某任务的幂等键与计数（任务结束时调用）。"""
        self._applied_keys.pop(task_id, None)
        self._attempt_counts.pop(task_id, None)

    def _anchor_not_found_message(self, path: str, old_content: str, original: str) -> str:
        """锚点未命中时回显三段：错误类型 + 拟应用内容 + 原文相关窗口。

        **论文实测三者缺一都会恶化**（SWE-agent ACI 设计）。
        """
        wanted_first_line = old_content.splitlines()[0].strip() if old_content else ""
        # 在原文中找最相似的行，给模型一个参照
        similar: list[str] = []
        if wanted_first_line:
            key = wanted_first_line[:40]
            for i, line in enumerate(original.splitlines(), start=1):
                if key and key in line:
                    similar.append(f"  {i:6d}\t{line[:200]}")
                if len(similar) >= 5:
                    break

        parts = [
            f"锚点未命中：{path}",
            "",
            "【错误类型】anchor_not_found —— old_content 在文件中不存在（精确匹配失败）",
            "",
            "【你提供的 old_content（前 5 行）】",
            "  " + "\n  ".join(old_content.splitlines()[:5])[:500],
        ]
        if similar:
            parts.extend(
                [
                    "",
                    "【文件中包含相似内容的行（可能你的缩进或内容有差异）】",
                    *similar,
                ]
            )
        else:
            parts.extend(
                [
                    "",
                    f"【文件前 {self._CONTEXT_WINDOW_LINES} 行】",
                    "  "
                    + "\n  ".join(
                        f"{i:6d}\t{line[:200]}"
                        for i, line in enumerate(
                            original.splitlines()[: self._CONTEXT_WINDOW_LINES], start=1
                        )
                    ),
                ]
            )
        parts.extend(
            [
                "",
                "【如何修正】用 read_file 读取该文件当前内容，"
                "复制**精确**的原文（含缩进与空行）作为 old_content。",
            ]
        )
        return "\n".join(parts)

    def _syntax_error_message(
        self, path: str, exc: SyntaxError, validated: ApplyPatchInput, original: str
    ) -> str:
        """语法错误时回显三段。"""
        # 原文相关窗口：语法错误所在行附近
        lineno = exc.lineno or 1
        lines = original.splitlines()
        start = max(0, lineno - 1 - self._CONTEXT_WINDOW_LINES // 2)
        end = min(len(lines), lineno + self._CONTEXT_WINDOW_LINES // 2)
        window = "\n".join(f"  {i:6d}\t{lines[i - 1][:200]}" for i in range(start + 1, end + 1))
        return "\n".join(
            [
                f"补丁会导致语法错误：{path}",
                "",
                f"【错误类型】{exc.msg}（第 {lineno} 行，第 {exc.offset} 列）",
                "",
                "【你提供的 new_content】",
                "  " + "\n  ".join(validated.new_content.splitlines()[:15])[:800],
                "",
                f"【原文件第 {start + 1}-{end} 行（未修改）】",
                window,
                "",
                "【如何修正】检查 new_content 的括号、缩进、引号是否配对。"
                "**原文件未被修改**，修正后重新提交。",
            ]
        )


def patch_fingerprint(path: str, old_content: str, new_content: str) -> str:
    """生成补丁指纹（用于去重与审计）。"""
    payload = f"{path}\x00{old_content}\x00{new_content}".encode()
    return hashlib.sha256(payload).hexdigest()[:16]
