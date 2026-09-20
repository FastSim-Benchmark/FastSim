"""Human error presentation; portable JSON payloads remain untouched."""
import re


def render_error(payload):
    from rich.console import Console, Group
    from rich.panel import Panel
    from rich.table import Table
    from rich.text import Text

    message = str(payload['message'])
    cleanup = re.search(r'\s*\(\+(\d+) cleanup failures\)\s*$', message)
    primary = message[:cleanup.start()] if cleanup else message
    # Split only typed exception wrappers, never arbitrary colon-separated data
    # such as URLs, file paths, or user messages.
    parts = re.split(r': (?=[A-Za-z_][\w.]*(?:Error|Exception): )', primary)
    root = parts[-1].strip()
    # Present wrappers as a compact diagnostic table. It keeps the important
    # fields aligned and prevents a long exception message from becoming a
    # wide, visually flat tree.
    context = Table(show_header=True, header_style='bold cyan', box=None, pad_edge=False)
    context.add_column('Layer', style='cyan', no_wrap=True)
    context.add_column('Exception', style='yellow', no_wrap=True)
    context.add_column('What failed', overflow='fold')
    for index, part in enumerate(parts[:-1], 1):
        match = re.match(r'(?P<kind>[A-Za-z_][\w.]*(?:Error|Exception)):\s*(?P<detail>.*)', part)
        if match:
            kind, detail = match.group('kind'), match.group('detail')
        else:
            kind, detail = 'operation', part
        context.add_row(str(index), kind, detail)
    if parts[:-1]:
        content = [context]
    else:
        content = []
    content.append(Panel(Text(root, style='bold white'), title='Root cause', border_style='bright_red', expand=False))
    if cleanup:
        content.append(Text(f"Additional cleanup failures: {cleanup.group(1)} (details not included in this error)", style='yellow'))
    content.append(Text(f"Error code: {payload['error_type']}", style='dim'))
    # Retain the exact transport message for copying and support diagnostics.
    content.append(Panel(Text(message, style='dim'), title='Original diagnostic', border_style='dim', expand=False))
    Console(stderr=True).print(Panel(Group(*content), title='FastSim run failed', border_style='red', padding=(1, 2)))
