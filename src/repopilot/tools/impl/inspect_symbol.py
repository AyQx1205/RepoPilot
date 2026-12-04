"""inspect_symbol 工具：查看代码符号。

Phase 1 用正则 + 简易解析；Phase 4 换成完整 AST 符号索引。
"""

from __future__ import annotations

import ast
import re
from typing import ClassVar

from pydantic import BaseModel, Field

from repopilot.domain.types import ToolPermission
from repopilot.exceptions import BusinessError
from repopilot.tools.base import Tool, ToolContext, ToolInputBase

__all__ = ["InspectSymbolTool"]


class InspectSymbolInput(ToolInputBase):
    """inspect_symbol 输入。"""

    symbol: str = Field(
        min_length=1,
        max_length=200,
        description="符号名（函数名、类名、变量名）。不含括号。",
    )
    path: str | None = Field(
        default=None,
        max_length=500,
        description="限定在某个文件内查找。省略则在整个仓库查找。",
    )


class SymbolInfo(BaseModel):
    """单个符号信息。"""

    model_config = {"frozen": True, "extra": "forbid"}

    name: str
    kind: str = Field(description="function / class / method / variable / import")
    file: str
    line: int = Field(ge=1)
    end_line: int = Field(ge=1)
    signature: str = Field(default="", description="签名（函数参数 / 类基类）")
    docstring: str = Field(default="", description="docstring 首段（截断）")
    decorators: list[str] = Field(default_factory=list)


class InspectSymbolOutput(BaseModel):
    """inspect_symbol 输出。"""

    model_config = {"frozen": True, "extra": "forbid"}

    symbol: str
    definitions: list[SymbolInfo]
    count: int = Field(ge=0)
    truncated: bool = False


class InspectSymbolTool(Tool[InspectSymbolInput, InspectSymbolOutput]):
    """查看代码符号定义。

    **何时用**：已知函数/类名，想知道它定义在哪、签名是什么、是否有 docstring。
    **何时不用**：不知道符号名时用 ``search_code`` 搜索。
    """

    name: ClassVar[str] = "inspect_symbol"
    description: ClassVar[str] = (
        "查找函数、类、方法或变量的定义位置与签名。"
        "返回文件、行号范围、签名与 docstring 摘要。"
        "已知符号名时用它比 search_code 更精确；不知道符号名时用 search_code。"
    )
    permission: ClassVar[ToolPermission] = ToolPermission.L0_READONLY
    input_model: ClassVar[type[BaseModel]] = InspectSymbolInput
    output_model: ClassVar[type[BaseModel]] = InspectSymbolOutput

    _MAX_DEFS: ClassVar[int] = 20
    _MAX_DOCSTRING: ClassVar[int] = 300

    async def _execute(
        self, validated: InspectSymbolInput, ctx: ToolContext
    ) -> InspectSymbolOutput:
        if validated.path:
            files = [validated.path]
        else:
            files = ctx.workspace.list_files(pattern="*.py", max_results=500)

        definitions: list[SymbolInfo] = []
        for rel in files:
            if not rel.endswith(".py"):
                continue
            try:
                result = ctx.workspace.read_file(rel, start_line=1)
            except BusinessError:
                # 二进制 / 编码问题等：跳过该文件继续
                continue
            # read_file 返回带行号文本，这里需要原始源码做 AST
            source = self._strip_line_numbers(result.content)
            definitions.extend(self._extract(source, rel, validated.symbol))
            if len(definitions) >= self._MAX_DEFS:
                break

        truncated = len(definitions) > self._MAX_DEFS
        definitions = definitions[: self._MAX_DEFS]

        return InspectSymbolOutput(
            symbol=validated.symbol,
            definitions=definitions,
            count=len(definitions),
            truncated=truncated,
        )

    @staticmethod
    def _strip_line_numbers(numbered: str) -> str:
        """去掉 read_file 的行号前缀，还原源码。"""
        lines: list[str] = []
        for line in numbered.splitlines():
            if line.startswith("... [已截断"):
                break
            if "\t" in line:
                # 格式 `行号\t内容`
                _, _, rest = line.partition("\t")
                lines.append(rest)
            else:
                lines.append(line)
        return "\n".join(lines)

    def _extract(self, source: str, rel_path: str, symbol: str) -> list[SymbolInfo]:
        """用 AST 提取符号定义。"""
        try:
            tree = ast.parse(source, filename=rel_path)
        except SyntaxError:
            # 语法错误的文件降级为正则匹配
            return self._extract_regex(source, rel_path, symbol)

        found: list[SymbolInfo] = []

        def visit(node: ast.AST, prefix: str = "") -> None:
            for child in ast.iter_child_nodes(node):
                name = getattr(child, "name", None)
                if isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef):
                    kind = "method" if prefix else "function"
                    full = f"{prefix}{name}" if prefix else str(name)
                    if name == symbol or full == symbol:
                        found.append(self._func_info(child, full, kind, rel_path))
                    # 递归进类/函数体找嵌套定义
                    visit(child, prefix=f"{full}.")
                elif isinstance(child, ast.ClassDef):
                    if name == symbol:
                        found.append(self._class_info(child, rel_path))
                    visit(child, prefix=f"{name}.")
                elif isinstance(child, ast.Assign) and not prefix:
                    for target in child.targets:
                        if isinstance(target, ast.Name) and target.id == symbol:
                            found.append(
                                SymbolInfo(
                                    name=symbol,
                                    kind="variable",
                                    file=rel_path,
                                    line=child.lineno,
                                    end_line=getattr(child, "end_lineno", child.lineno),
                                    signature=self._unparse_safe(child.value),
                                )
                            )

        visit(tree)
        return found

    def _func_info(
        self, node: ast.FunctionDef | ast.AsyncFunctionDef, name: str, kind: str, rel: str
    ) -> SymbolInfo:
        args = [a.arg for a in node.args.args]
        if node.args.vararg:
            args.append(f"*{node.args.vararg.arg}")
        if node.args.kwarg:
            args.append(f"**{node.args.kwarg.arg}")
        prefix = "async def" if isinstance(node, ast.AsyncFunctionDef) else "def"
        signature = f"{prefix} {name}({', '.join(args)})"
        if node.returns is not None:
            signature += f" -> {self._unparse_safe(node.returns)}"
        return SymbolInfo(
            name=name,
            kind=kind,
            file=rel,
            line=node.lineno,
            end_line=getattr(node, "end_lineno", node.lineno),
            signature=signature,
            docstring=self._docstring(node),
            decorators=[self._unparse_safe(d) for d in node.decorator_list],
        )

    def _class_info(self, node: ast.ClassDef, rel: str) -> SymbolInfo:
        bases = [self._unparse_safe(b) for b in node.bases]
        signature = f"class {node.name}({', '.join(bases)})" if bases else f"class {node.name}"
        return SymbolInfo(
            name=node.name,
            kind="class",
            file=rel,
            line=node.lineno,
            end_line=getattr(node, "end_lineno", node.lineno),
            signature=signature,
            docstring=self._docstring(node),
            decorators=[self._unparse_safe(d) for d in node.decorator_list],
        )

    def _docstring(self, node: ast.AST) -> str:
        doc = ast.get_docstring(node)  # type: ignore[arg-type]
        if not doc:
            return ""
        first = doc.strip().split("\n\n")[0]
        if len(first) > self._MAX_DOCSTRING:
            return first[: self._MAX_DOCSTRING] + "..."
        return first

    @staticmethod
    def _unparse_safe(node: ast.AST | None) -> str:
        if node is None:
            return ""
        try:
            return ast.unparse(node)
        except (AttributeError, ValueError):
            return "<complex>"

    def _extract_regex(self, source: str, rel: str, symbol: str) -> list[SymbolInfo]:
        """AST 解析失败时的正则降级。"""
        pattern = re.compile(
            rf"^\s*(?:async\s+)?(def|class)\s+{re.escape(symbol)}\s*[\(:]",
            re.MULTILINE,
        )
        found: list[SymbolInfo] = []
        for match in pattern.finditer(source):
            line = source[: match.start()].count("\n") + 1
            found.append(
                SymbolInfo(
                    name=symbol,
                    kind="function" if match.group(1) == "def" else "class",
                    file=rel,
                    line=line,
                    end_line=line,
                    signature=match.group(0).strip().rstrip(":("),
                )
            )
        return found
