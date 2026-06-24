from flask import Flask, request, jsonify
from flask_cors import CORS
import imaplib
import re
import os
import base64

app = Flask(__name__)
CORS(app)

IMAP_SERVER = os.environ.get("IMAP_SERVER", "imap.mxhichina.com")
IMAP_PORT   = int(os.environ.get("IMAP_PORT", 993))
EMAIL_USER  = os.environ.get("EMAIL_USER", "")
EMAIL_PASS  = os.environ.get("EMAIL_PASS", "")
API_KEY     = os.environ.get("API_KEY", "kol-tracker-secret")

# 邮件标签 → 状态映射
LABEL_STATUS_MAP = {
    "有回复":     "有回复",
    "报价":       "报价",
    "谈判battle": "谈判battle",
    "初步合作":   "初步合作",
    "失败":       "失败",
    "邮箱异常":   "失败-邮箱异常",
    "已建联":     "已建联",
}

# 状态优先级
STATUS_PRIORITY = {
    "已建联":        0,
    "有回复":        1,
    "失败":          1,
    "失败-邮箱异常": 1,
    "报价":          2,
    "谈判battle":    3,
    "初步合作":      4,
}

# 扫描标签时跳过这些文件夹
SKIP_KEYWORDS = [
    "draft", "sent", "delet", "junk", "spam", "trash",
    "草稿", "已发", "已删", "垃圾", "杂七杂八"
]


def check_api_key(req):
    key = req.headers.get("X-API-Key") or req.args.get("api_key")
    return key == API_KEY


def higher_status(a, b):
    if not a: return b or ""
    if not b: return a
    return a if STATUS_PRIORITY.get(a, 0) >= STATUS_PRIORITY.get(b, 0) else b


def decode_modified_utf7(s):
    """解码 IMAP modified UTF-7 编码的中文文件夹名"""
    if isinstance(s, bytes):
        s = s.decode("ascii", errors="replace")
    result = []
    i = 0
    while i < len(s):
        if s[i] == '&':
            j = s.find('-', i + 1)
            if j == -1:
                result.append(s[i:]); break
            b64 = s[i+1:j]
            if b64 == '':
                result.append('&')
            else:
                try:
                    b64_fixed = b64.replace(',', '/')
                    pad = (4 - len(b64_fixed) % 4) % 4
                    result.append(base64.b64decode(b64_fixed + '=' * pad).decode('utf-16-be'))
                except Exception:
                    result.append(s[i:j+1])
            i = j + 1
        else:
            result.append(s[i]); i += 1
    return ''.join(result)


def list_all_folders(mail):
    folders = []
    status, folder_list = mail.list()
    if status != "OK":
        return folders
    for item in folder_list:
        if not item: continue
        raw_str = item.decode("ascii", errors="replace") if isinstance(item, bytes) else str(item)
        m = re.search(r'"([^"]+)"\s*$', raw_str)
        raw_name = m.group(1) if m else raw_str.rsplit(" ", 1)[-1].strip().strip('"')
        decoded_name = decode_modified_utf7(raw_name)
        folders.append((decoded_name, raw_name))
    return folders


def extract_sender(raw_bytes):
    try:
        for line in raw_bytes.decode("utf-8", errors="ignore").splitlines():
            if line.lower().startswith("from:"):
                found = re.findall(r"[\w.\-+]+@[\w.\-]+\.[a-zA-Z]{2,}", line)
                if found: return found[0].lower()
    except Exception:
        pass
    return None


def scan_inbox(mail, limit=500):
    """收件箱所有发件人 → 状态=有回复"""
    result = {}
    try:
        mail.select("INBOX", readonly=True)
        _, messages = mail.uid("search", None, "ALL")
        if not messages[0]: return result
        uids = messages[0].split()[-limit:]
        _, data = mail.uid("fetch", b",".join(uids), "(BODY.PEEK[HEADER.FIELDS (FROM)])")
        for item in data:
            if not isinstance(item, tuple): continue
            sender = extract_sender(item[1])
            if sender: result[sender] = "有回复"
    except Exception as e:
        print(f"[app] 收件箱扫描出错: {e}")
    print(f"[app] 收件箱: {len(result)} 个发件人")
    return result


def scan_all_labels(mail, limit=300):
    """扫描所有文件夹的 X-Label/Keywords 标签 → 映射状态"""
    result = {}
    for decoded_name, raw_name in list_all_folders(mail):
        base = decoded_name.split("/")[-1].strip().lower()
        if any(k in base for k in SKIP_KEYWORDS):
            continue
        try:
            sel_st, _ = mail.select(f'"{raw_name}"', readonly=True)
            if sel_st != "OK": continue
            _, messages = mail.uid("search", None, "ALL")
            if not messages[0]: continue
            uids = messages[0].split()[-limit:]
            _, data = mail.uid("fetch", b",".join(uids),
                               "(BODY.PEEK[HEADER.FIELDS (FROM X-LABEL KEYWORDS)])")
            count = 0
            for item in data:
                if not isinstance(item, tuple): continue
                try:
                    lines = item[1].decode("utf-8", errors="ignore").splitlines()
                    from_line = label_line = kw_line = ""
                    for line in lines:
                        ll = line.lower()
                        if ll.startswith("from:"): from_line = line
                        elif ll.startswith("x-label:"): label_line = line
                        elif ll.startswith("keywords:"): kw_line = line
                    found = re.findall(r"[\w.\-+]+@[\w.\-]+\.[a-zA-Z]{2,}", from_line)
                    if not found: continue
                    sender = found[0].lower()
                    label_status = ""
                    for tag_line in [label_line, kw_line]:
                        if not tag_line: continue
                        for t in re.split(r"[,\s]+", tag_line.split(":", 1)[-1].strip()):
                            t = t.strip()
                            if t in LABEL_STATUS_MAP:
                                label_status = higher_status(label_status, LABEL_STATUS_MAP[t])
                    if label_status:
                        result[sender] = higher_status(result.get(sender, ""), label_status)
                        count += 1
                except Exception:
                    continue
            print(f"[app] [{decoded_name}] 有标签: {count}")
        except Exception as e:
            print(f"[app] 扫描 {decoded_name} 出错: {e}")
    return result


def get_all_sender_statuses():
    """
    两套逻辑并行：
    1. 收件箱发件人 → 有回复
    2. 所有文件夹邮件标签 → 对应状态
    取优先级更高的
    """
    mail = imaplib.IMAP4_SSL(IMAP_SERVER, IMAP_PORT)
    mail.login(EMAIL_USER, EMAIL_PASS)
    inbox = scan_inbox(mail)
    labels = scan_all_labels(mail)
    mail.logout()
    final = {}
    for sender in set(inbox) | set(labels):
        final[sender] = higher_status(inbox.get(sender, ""), labels.get(sender, ""))
    print(f"[app] 最终 {len(final)} 个发件人")
    return final


@app.route("/health")
def health():
    return jsonify({"status": "ok", "message": "KOL邮件追踪API运行中"})


@app.route("/replied-emails")
def replied_emails():
    if not check_api_key(request):
        return jsonify({"error": "Unauthorized"}), 401
    try:
        statuses = get_all_sender_statuses()
        return jsonify({"success": True, "sender_statuses": statuses,
                        "replied_emails": list(statuses.keys()), "count": len(statuses)})
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500


@app.route("/check-new")
def check_new():
    if not check_api_key(request):
        return jsonify({"error": "Unauthorized"}), 401
    try:
        statuses = get_all_sender_statuses()
        return jsonify({"success": True, "has_new": len(statuses) > 0,
                        "sender_statuses": statuses, "new_senders": list(statuses.keys()),
                        "count": len(statuses)})
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)))
