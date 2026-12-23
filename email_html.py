"""Responsive digest email HTML for Android Gmail and iPhone Mail.

Android Gmail strips/ignores much of <style> and media queries and does not
reliably scroll wide tables sideways, so nothing here depends on them:
every rule is inline, the container is capped at 600px, and Markdown
tables are rendered as stacked cards (one block per row, label above
value) instead of multi-column tables that overflow a phone screen.
"""

import markdown
from bs4 import BeautifulSoup

FONT = "-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Arial,sans-serif"
WRAP = "overflow-wrap:anywhere;word-break:break-word;"

_INLINE = {
    "h1": f"font-family:{FONT};font-size:20px;line-height:1.3;color:#1a1a1a;margin:18px 0 10px;{WRAP}",
    "h2": f"font-family:{FONT};font-size:16px;line-height:1.35;color:#202124;margin:22px 0 8px;padding-bottom:6px;border-bottom:1px solid #eaeaea;{WRAP}",
    "h3": f"font-family:{FONT};font-size:15px;line-height:1.35;color:#202124;margin:18px 0 6px;{WRAP}",
    "h4": f"font-family:{FONT};font-size:14px;line-height:1.35;color:#202124;margin:14px 0 6px;{WRAP}",
    "p": f"font-family:{FONT};font-size:14px;line-height:1.6;color:#333333;margin:0 0 10px;{WRAP}",
    "ul": f"font-family:{FONT};font-size:14px;line-height:1.6;color:#333333;margin:0 0 12px;padding-left:20px;",
    "ol": f"font-family:{FONT};font-size:14px;line-height:1.6;color:#333333;margin:0 0 12px;padding-left:20px;",
    "li": f"font-family:{FONT};font-size:14px;line-height:1.6;color:#333333;margin:0 0 8px;{WRAP}",
    "a": "color:#1a73e8;text-decoration:underline;overflow-wrap:anywhere;word-break:break-all;",
    "strong": "color:#202124;",
    "blockquote": f"font-family:{FONT};font-size:14px;line-height:1.6;color:#5f6368;margin:0 0 12px;padding:8px 12px;border-left:3px solid #dadce0;{WRAP}",
    "code": "font-family:monospace;font-size:13px;overflow-wrap:anywhere;word-break:break-all;",
    "hr": "border:none;border-top:1px solid #eaeaea;margin:18px 0;",
    "img": "max-width:100%;height:auto;",
}


def _cell_html(cell):
    return "".join(str(node) for node in cell.contents).strip()


def _table_to_cards(soup, table):
    headers = [th.get_text(" ", strip=True) for th in table.find_all("th")]
    body_rows = []
    tbody = table.find("tbody")
    rows = tbody.find_all("tr", recursive=False) if tbody else table.find_all("tr")
    for row in rows:
        cells = row.find_all("td", recursive=False)
        if cells:
            body_rows.append(cells)

    container = soup.new_tag("div")
    container["style"] = "margin:12px 0;"
    if not body_rows:  # header-only or malformed: keep text, drop the table
        container.string = table.get_text(" ", strip=True)
        table.replace_with(container)
        return

    for cells in body_rows:
        card = soup.new_tag("div")
        card["style"] = (
            "border:1px solid #e0e0e0;border-radius:6px;"
            "padding:10px 12px;margin:0 0 10px;background:#ffffff;"
        )
        for i, cell in enumerate(cells):
            value = _cell_html(cell)
            if not value:
                continue
            if i == 0:
                block = BeautifulSoup(
                    f'<div style="font-family:{FONT};font-size:15px;'
                    f'font-weight:700;line-height:1.4;color:#202124;'
                    f'margin:0 0 6px;{WRAP}">{value}</div>',
                    "html.parser",
                ).div
            else:
                label = headers[i] if i < len(headers) else ""
                label_html = (
                    f'<div style="font-family:{FONT};font-size:11px;'
                    f'font-weight:700;letter-spacing:0.4px;'
                    f'text-transform:uppercase;color:#80868b;'
                    f'margin:8px 0 2px;">{label}</div>'
                    if label else ""
                )
                block = BeautifulSoup(
                    f"<div>{label_html}"
                    f'<div style="font-family:{FONT};font-size:14px;'
                    f'line-height:1.55;color:#333333;{WRAP}">{value}</div></div>',
                    "html.parser",
                ).div
            card.append(block)
        container.append(card)
    table.replace_with(container)


def render_digest_html(markdown_content, title, footer, accent="#1a73e8"):
    html_body = markdown.markdown(
        markdown_content, extensions=["extra", "nl2br", "tables"]
    )
    soup = BeautifulSoup(html_body, "html.parser")
    for table in soup.find_all("table"):
        _table_to_cards(soup, table)
    for tag_name, style in _INLINE.items():
        for tag in soup.find_all(tag_name):
            tag["style"] = style
    for tag in soup.find_all(True):
        tag.attrs.pop("class", None)
        tag.attrs.pop("align", None)
        tag.attrs.pop("width", None)
        tag.attrs.pop("height", None)

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<meta name="color-scheme" content="light">
<meta name="supported-color-schemes" content="light">
<title>{title}</title>
</head>
<body style="margin:0;padding:0;background:#f4f6f8;">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="width:100%;border-collapse:collapse;background:#f4f6f8;">
<tr><td align="center" style="padding:12px 8px;">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="width:100%;max-width:600px;border-collapse:collapse;background:#ffffff;border-top:4px solid {accent};border-radius:8px;">
<tr><td style="padding:18px 16px;font-family:{FONT};">
<h1 style="font-family:{FONT};font-size:20px;line-height:1.3;color:#1a1a1a;margin:0 0 14px;padding-bottom:10px;border-bottom:2px solid #eaeaea;{WRAP}">{title}</h1>
{soup}
<div style="font-family:{FONT};margin-top:22px;font-size:11px;color:#80868b;text-align:center;border-top:1px solid #eaeaea;padding-top:12px;">{footer}</div>
</td></tr>
</table>
</td></tr>
</table>
</body>
</html>"""
