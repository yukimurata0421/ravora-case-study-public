"""Inspect static imports in the package without importing it."""

import argparse
import ast
from collections import Counter
import importlib.util
import json
from pathlib import Path


def components(graph):
    """Return strongly connected components with more than one module."""
    index, low, stack, active, groups = {}, {}, [], set(), []

    def walk(name):
        index[name] = low[name] = len(index)
        stack.append(name)
        active.add(name)
        for target in sorted(graph[name]):
            if target not in index:
                walk(target)
                low[name] = min(low[name], low[target])
            elif target in active:
                low[name] = min(low[name], index[target])
        if index[name] == low[name]:
            group = []
            while True:
                item = stack.pop()
                active.remove(item)
                group.append(item)
                if item == name:
                    break
            if len(group) > 1:
                groups.append(sorted(group))

    for name in sorted(graph):
        if name not in index:
            walk(name)
    return sorted(groups, key=lambda g: (-len(g), g))


def dependencies(root):
    src = root / 'src'
    files = {}
    for path in sorted((src / 'ravora').rglob('*.py')):
        parts = path.relative_to(src).with_suffix('').parts
        name = '.'.join(parts[:-1] if parts[-1] == '__init__' else parts)
        files[name] = path
    direct = {name: set() for name in files}
    all_imports = {name: set() for name in files}
    lines = {}
    for name, path in files.items():
        text = path.read_text(encoding='utf8')
        lines[name] = len(text.splitlines())
        tree = ast.parse(text, filename=str(path))
        package = name if path.name == '__init__.py' else name.rpartition('.')[0]
        for stmt in ast.walk(tree):
            if isinstance(stmt, ast.ImportFrom):
                source = importlib.util.resolve_name('.' * stmt.level + (stmt.module or ''), package)
                targets = [
                    f'{source}.{item.name}' if f'{source}.{item.name}' in files else source
                    for item in stmt.names
                ]
            elif isinstance(stmt, ast.Import):
                targets = [item.name for item in stmt.names]
            else:
                continue
            for target in targets:
                if target in files and name != target:
                    all_imports[name].add(target)
                    if stmt in tree.body:
                        direct[name].add(target)
    refs = Counter(t for targets in all_imports.values() for t in targets)
    return dict(
        modules=len(files),
        lines=sum(lines.values()),
        direct_edges=sum(map(len, direct.values())),
        edges=sum(map(len, all_imports.values())),
        direct_cycles=components(direct),
        cycles=components(all_imports),
        top_imported=sorted(refs.items(), key=lambda x: (-x[1], x[0]))[:12],
        largest=sorted(lines.items(), key=lambda x: (-x[1], x[0]))[:12],
        graph={
            n: dict(lines=lines[n], direct=sorted(direct[n]), nested=sorted(all_imports[n] - direct[n]))
            for n in files
        },
    )


def interactive(result, root):
    """Build a standalone index using repository-relative paths and import counts."""
    paths = {}
    for name in result['graph']:
        relative = Path('src', *name.split('.'))
        path = relative / '__init__.py' if (root / relative).is_dir() else relative.with_suffix('.py')
        if not (root / path).is_file():
            raise ValueError(f'Unexpected module {name}')
        paths[name] = path.as_posix()
    data = json.dumps(dict(**result, paths=paths), separators=(',', ':'), sort_keys=True)
    template = Path(__file__).with_suffix('.html').read_text()
    marker = '/* MODULE_GRAPH */null'
    if template.count(marker) != 1:
        raise ValueError('Missing graph placeholder')
    return template.replace(marker, data.replace('<', r'\u003c'))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('root', nargs='?', type=Path, default=Path(__file__).resolve().parents[1])
    output = parser.add_mutually_exclusive_group()
    output.add_argument('--summary', action='store_true')
    output.add_argument('--html', action='store_true', help='Write the interactive dependency map to stdout.')
    args = parser.parse_args()
    result = dependencies(args.root)
    if args.summary:
        del result['graph']
        for key in ('direct_cycles', 'cycles'):
            result[key] = list(map(len, result[key]))
    print(interactive(result, args.root).rstrip('\n') if args.html else json.dumps(result, indent=2, ensure_ascii=False))
