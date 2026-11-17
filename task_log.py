"""Pure helpers that turn a raw task log tail into a readable notification."""
import re

ANSI_RE = re.compile(r'\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[@-Z\\-_])')
TAIL_MAX_LINES = 40
TAIL_MAX_CHARS = 3000
KEY_ERROR_MAX_LINES = 5
KEY_ERROR_LINE_CHARS = 300
TRACEBACK_MARK = 'Traceback (most recent call last)'
ERROR_LINE_RE = re.compile(
    r'(Error|Exception|Killed|out of memory|No such file|Segmentation fault|core dumped)',
    re.IGNORECASE,
)


def clean_log_tail(text: str, max_lines: int = TAIL_MAX_LINES,
                   max_chars: int = TAIL_MAX_CHARS) -> str:
    """Strip colors, collapse progress-bar rewrites, drop blanks, keep the end."""
    lines = clean_log_lines(text)
    result = '\n'.join(lines[-max_lines:])
    if len(result) > max_chars:
        result = result[-max_chars:]
        # Do not start in the middle of a line.
        result = result.split('\n', 1)[1] if '\n' in result else result
    return result


def clean_log_lines(text: str) -> list[str]:
    text = ANSI_RE.sub('', text or '').replace('\r\n', '\n')
    lines = []
    for raw in text.split('\n'):
        # A carriage return rewrites the line; only the last piece is visible.
        line = raw.rsplit('\r', 1)[-1].rstrip()
        if line.strip():
            lines.append(line)
    return lines


def extract_key_errors(text: str, max_lines: int = KEY_ERROR_MAX_LINES) -> list[str]:
    """The last Python exception line, or else the last lines that look like errors."""
    lines = clean_log_lines(text)
    for idx in range(len(lines) - 1, -1, -1):
        if TRACEBACK_MARK not in lines[idx]:
            continue
        for follow in range(idx + 1, len(lines)):
            line = lines[follow]
            if line[:1] in (' ', '\t'):
                continue  # stack frames and the source lines under them
            found = [line]
            # An exception message may continue on following unindented lines.
            for extra in lines[follow + 1:follow + max_lines]:
                if extra[:1] in (' ', '\t') or TRACEBACK_MARK in extra:
                    break
                found.append(extra)
            return [_clip(item) for item in found[:max_lines]]
        break
    matched = []
    for line in lines:
        if ERROR_LINE_RE.search(line):
            line = _clip(line.strip())
            if line not in matched:
                matched.append(line)
    return matched[-max_lines:]


def failure_hint(exit_code, text: str = '') -> str:
    """Plain-language guess for well-known failures; empty when unknown."""
    lowered = (text or '').lower()
    if 'cuda out of memory' in lowered or 'cuda error: out of memory' in lowered:
        return '显存不够，可以减小 batch size，或换一张空闲显存更多的卡'
    if exit_code == 137 or re.search(r'^killed\b', lowered, re.MULTILINE):
        return '可能被系统杀掉（内存不足）'
    if exit_code in (130, 143):
        return '被手动中断或停止'
    if exit_code == 139 or 'segmentation fault' in lowered:
        return '程序崩溃了（段错误），可能是驱动、库版本或显存问题'
    if 'modulenotfounderror' in lowered or 'no module named' in lowered:
        return '缺少 Python 包，或没有激活正确的环境'
    if 'no such file or directory' in lowered:
        return '找不到文件或目录，请检查路径是否正确'
    return ''


def _clip(line: str) -> str:
    return line if len(line) <= KEY_ERROR_LINE_CHARS else line[:KEY_ERROR_LINE_CHARS] + '…'
