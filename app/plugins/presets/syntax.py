"""可选 JS/TS 语法树。只解析源码，不加载工作区中的库或执行脚本。"""

from functools import lru_cache


@lru_cache(maxsize=3)
def grammar(suffix):
    import tree_sitter_javascript as js
    import tree_sitter_typescript as ts
    from tree_sitter import Language

    func = {".tsx": ts.language_tsx, ".ts": ts.language_typescript}.get(suffix, js.language)
    return Language(func())


def symbols(suffix, content):
    from tree_sitter import Parser

    parser = Parser(grammar(suffix))
    stack = [(parser.parse(content).root_node, "")]
    while stack:
        node, owner = stack.pop()
        if node.type in {
            "function_declaration",
            "class_declaration",
            "method_definition",
            "interface_declaration",
            "type_alias_declaration",
            "enum_declaration",
            "variable_declarator",
        }:
            name = node.child_by_field_name("name")
            if name and name.type in {"identifier", "type_identifier", "property_identifier"}:
                owner = name.text.decode("utf8", "replace")
                yield ("symbol", node.start_point[0] + 1, owner)
        elif node.type == "call_expression":
            target = node.child_by_field_name("function")
            if target and target.type == "member_expression":
                target = target.child_by_field_name("property")
            if target and target.type in {"identifier", "property_identifier"}:
                yield (
                    "call",
                    node.start_point[0] + 1,
                    f"{owner or '<module>'} -> {target.text.decode('utf8', 'replace')}",
                )
        elif node.type == "import_statement":
            source = node.child_by_field_name("source")
            if source:
                yield (
                    "dependency",
                    node.start_point[0] + 1,
                    source.text.decode("utf8", "replace").strip("'\""),
                )
        stack.extend((child, owner) for child in reversed(node.named_children))


def apply(ctx):
    try:
        grammar(".ts")
    except (ValueError, TypeError, ImportError):
        return
    ctx.provide("syntax_reader", symbols)


plugin = dict(name="preset/syntax", apply=apply)
