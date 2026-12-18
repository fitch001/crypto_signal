"""定时清理日志：只删轮转/旧日志文件，绝不碰配置/数据库/会话。

规则：
- 只处理 data 目录下形如 app.log.<数字>（轮转备份）与 *.log.<数字>
  的文件；当前正在写的 app.log 本身不删（轮转由 RotatingFileHandler
  负责，2MB×3）。
- 超过保留天数（默认 7 天，按修改时间）的轮转日志删除。
- 日志总占用设上限（默认 16MB，含 app.log）：超限时从最旧的轮转
  日志开始删，直到降到上限以内。
- config.json / signals.db / *.session 等非日志文件永远不在删除范围。
"""
import logging, os, re, time

log = logging.getLogger("signal-app.logclean")

_ROTATED = re.compile(r"\.log\.\d+$")
MAX_TOTAL_BYTES = 16 * 1024 * 1024


def _log_files(data_dir):
    """(path, size, mtime, is_rotated) for log files only."""
    out = []
    try:
        names = os.listdir(data_dir)
    except OSError:
        return out
    for name in names:
        path = os.path.join(data_dir, name)
        if not os.path.isfile(path):
            continue
        if name == "app.log":
            rotated = False
        elif _ROTATED.search(name):
            rotated = True
        else:
            continue            # 配置/数据库/会话等一律不碰
        try:
            st = os.stat(path)
        except OSError:
            continue
        out.append((path, st.st_size, st.st_mtime, rotated))
    return out


def cleanup_logs(data_dir, keep_days=7, max_total_bytes=MAX_TOTAL_BYTES,
                 now=None):
    """Delete expired/overflow rotated logs. Returns stats dict."""
    now = time.time() if now is None else now
    try:
        keep_days = max(1, int(keep_days))
    except (TypeError, ValueError):
        keep_days = 7
    cutoff = now - keep_days * 86400
    files = _log_files(data_dir)
    deleted, freed = [], 0

    def _delete(path, size):
        nonlocal freed
        try:
            os.remove(path)
            deleted.append(os.path.basename(path))
            freed += size
            return True
        except OSError as e:
            log.warning("日志清理删除失败 %s: %s", path, e)
            return False

    remaining = []
    for path, size, mtime, rotated in files:
        if rotated and mtime < cutoff:
            if _delete(path, size):
                continue
        remaining.append((path, size, mtime, rotated))

    total = sum(size for _, size, _, _ in remaining)
    if total > max_total_bytes:
        # 超上限：最旧的轮转日志先删（当前 app.log 不删）
        for path, size, mtime, rotated in sorted(remaining,
                                                 key=lambda x: x[2]):
            if total <= max_total_bytes:
                break
            if not rotated:
                continue
            if _delete(path, size):
                total -= size

    stats = {"deleted": deleted, "freed_bytes": freed,
             "total_bytes": total, "keep_days": keep_days}
    log.info("日志清理完成：删除 %d 个过期/超限轮转日志，释放 %.1f KB，"
             "当前日志总占用 %.1f KB（保留 %d 天，上限 %.0f MB）",
             len(deleted), freed / 1024, total / 1024, keep_days,
             max_total_bytes / 1024 / 1024)
    return stats
