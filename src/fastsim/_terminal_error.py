"""Human error presentation; portable JSON payloads remain untouched."""
import re


def render_error(payload):
    from rich.console import Console, Group
    from rich.panel import Panel
    from rich.text import Text
    from rich.tree import Tree

    message = str(payload['message'])
    cleanup = re.search(r'\s*\(\+(\d+) cleanup failures\)\s*$', message)
    primary = message[:cleanup.start()] if cleanup else message
    # Split only typed exception wrappers, never arbitrary colon-separated data
    # such as URLs, file paths, or user messages.
    parts = re.split(r': (?=[A-Za-z_][\w.]*(?:Error|Exception): )', primary)
    root = parts[-1]
    content = [Text(root, style='bold red')]
    if len(parts) > 1:
        tree = Tree(Text('Failure context', style='bold'))
        branch = tree
        for part in parts[:-1]:
            branch = branch.add(Text(part))
        content.append(tree)
    if cleanup:
        content.append(Text(f"Additional cleanup failures: {cleanup.group(1)} (details not included in this error)", style='yellow'))
    content.append(Text(f"Error code: {payload['error_type']}", style='dim'))
    # Retain the exact transport message for copying and support diagnostics.
    content.append(Text('Original diagnostic', style='dim'))
    content.append(Text(message, style='dim'))
    Console(stderr=True).print(Panel(Group(*content), title='FastSim run failed', border_style='red'))
