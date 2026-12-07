# -*- coding: utf-8 -*-
"""超星字体反爬解码器（Python 版，算法与 Java FontDecoder 一致）。

页面 #cxSecretStyle 里塞了 base64 TTF，每个码点对应的字形轮廓是**真字**的轮廓。
把每个字形的轮廓按固定规则算 MD5，反查 font_map_table.json（字形名 → 轮廓哈希），
就知道每个码点实际该显示成什么字。

轮廓哈希算法必须与映射表生成时一字不差：
  逐条轮廓、逐点拼「x + y + (flags & 1)」，再整体 MD5（见 Java hashGlyph）。
"""

import base64
import hashlib
import json
import os
import re
import struct

# 康熙部首 → 正常汉字（与 Java KX_RADICALS_TAB 完全一致）
_KX_KEYS = ("⼀⼁⼂⼃⼄⼅⼆⼇⼈⼉⼊⼋⼌⼍⼎⼏⼐⼑⼒⼓⼔⼕⼖⼗⼘⼙⼚⼛⼜⼝⼞⼟⼠⼡⼢⼣⼤⼥⼦⼧⼨⼩⼪⼫⼬⼭⼮⼯⼰⼱⼲⼳⼴⼵⼶⼷⼸⼹⼺⼻⼼⼽⼾⼿⽀⽁⽂⽃⽄⽅⽆⽇⽈⽉⽊⽋⽌⽍⽎⽏⽐⽑⽒⽓⽔⽕⽖⽗⽘⽙⽚⽛⽜⽝⽞⽟⽠⽡⽢⽣⽤⽥⽦⽧⽨⽩⽪⽫⽬⽭⽮⽯⽰⽱⽲⽳⽴⽵⽶⽷⽸⽹⽺⽻⽼⽽⽾⽿⾀⾁⾂⾃⾄⾅⾆⾇⾈⾉⾊⾋⾌⾍⾎⾏⾐⾑⾒⾓⾔⾕⾖⾗⾘⾙⾚⾛⾜⾝⾞⾟⾠⾡⾢⾣⾤⾥⾦⾧⾨⾩⾪⾫⾬⾭⾮⾯⾰⾱⾲⾳⾴⾵⾶⾷⾸⾹⾺⾻⾼髙⾽⾾⾿⿀⿁⿂⿃⿄⿅⿆⿇⿈⿉⿊⿋⿌⿍⿎⿏⿐⿑⿒⿓⿔⿕⺠⻬⻩⻢⻜⻅⺟⻓")
_KX_VALS = ("一丨丶丿乙亅二亠人儿入八冂冖冫几凵刀力勹匕匚匸十卜卩厂厶又口囗土士夂夊夕大女子宀寸小尢尸屮山巛工己巾干幺广廴廾弋弓彐彡彳心戈戶手支攴文斗斤方无日曰月木欠止歹殳毋比毛氏气水火爪父爻爿片牙牛犬玄玉瓜瓦甘生用田疋疒癶白皮皿目矛矢石示禸禾穴立竹米糸缶网羊羽老而耒耳聿肉臣自至臼舌舛舟艮色艸虍虫血行衣襾見角言谷豆豕豸貝赤走足身車辛辰辵邑酉采里金長門阜隶隹雨青非面革韋韭音頁風飛食首香馬骨高高髟鬥鬯鬲鬼魚鳥鹵鹿麥麻黃黍黑黹黽鼎鼓鼠鼻齊齒龍龜龠民齐黄马飞见母长")
KX_RADICALS = {ord(k): v for k, v in zip(_KX_KEYS, _KX_VALS)}

_MAP_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                         "font_map_table.json")
_hash_to_char = None


def _load_hash_map():
    global _hash_to_char
    if _hash_to_char is None:
        with open(_MAP_PATH, encoding="utf-8") as f:
            char_map = json.load(f)
        _hash_to_char = {v.lower(): k for k, v in char_map.items()}
    return _hash_to_char


# ---------------------------------------------------------------- TTF 解析

def _read_table(data, tag):
    """从 TTF 里按 tag 取出表数据。"""
    num = struct.unpack_from(">H", data, 4)[0]
    for i in range(num):
        off = 12 + i * 16
        t = data[off:off + 4].decode("latin1")
        start, length = struct.unpack_from(">II", data, off + 8)
        if t == tag:
            return data[start:start + length]
    return None


def _parse_cmap_format4(table):
    """解析 cmap format 4，返回 {codepoint: glyph_id}。"""
    seg_count_x2 = struct.unpack_from(">H", table, 6)[0]
    n = seg_count_x2 // 2
    ends = struct.unpack_from(">" + "H" * n, table, 14)
    starts_off = 16 + seg_count_x2
    starts = struct.unpack_from(">" + "H" * n, table, starts_off)
    deltas_off = starts_off + seg_count_x2
    deltas = struct.unpack_from(">" + "h" * n, table, deltas_off)
    range_off = deltas_off + seg_count_x2
    range_offsets = struct.unpack_from(">" + "H" * n, table, range_off)

    out = {}
    for i in range(n):
        s, e = starts[i], ends[i]
        if s > e or s == 0xFFFF:
            continue
        d, ro = deltas[i], range_offsets[i]
        for c in range(s, min(e, 0xFFFE) + 1):
            if ro == 0:
                gid = (c + d) & 0xFFFF
            else:
                pos = range_off + i * 2 + ro + (c - s) * 2
                if pos + 2 > len(table):
                    continue
                g = struct.unpack_from(">H", table, pos)[0]
                gid = (g + d) & 0xFFFF if g else 0
            if gid:
                out[c] = gid
    return out


def _parse_glyf(glyf, loca, index_to_loc_format, glyph_count):
    """解析 glyf 表，返回 {glyph_id: [(x,y,flag), ...]}。"""
    if index_to_loc_format == 0:
        loca_vals = [x * 2 for x in struct.unpack_from(">" + "H" * (glyph_count + 1), loca, 0)]
    else:
        loca_vals = list(struct.unpack_from(">" + "I" * (glyph_count + 1), loca, 0))

    result = {}
    for gid in range(glyph_count):
        start, end = loca_vals[gid], loca_vals[gid + 1]
        if end <= start or start >= len(glyf):
            continue
        g = glyf[start:end]
        if len(g) < 10:
            continue
        n_contours = struct.unpack_from(">h", g, 0)[0]
        if n_contours <= 0:
            continue
        ends = struct.unpack_from(">" + "H" * n_contours, g, 10)
        n_points = ends[-1] + 1 if ends else 0
        if n_points == 0:
            continue
        p = 10 + n_contours * 2
        instr_len = struct.unpack_from(">H", g, p)[0]
        p += 2 + instr_len

        # 读 flags（repeat 标志要展开）
        flags = []
        while len(flags) < n_points and p < len(g):
            f = g[p]
            p += 1
            flags.append(f)
            if f & 0x08:  # repeat
                rep = g[p]
                p += 1
                flags.extend([f] * rep)
        flags = flags[:n_points]

        # 读 x 坐标
        xs, prev = [], 0
        for f in flags:
            if f & 0x02:
                dx = g[p]; p += 1
                dx = dx if f & 0x10 else -dx
            elif f & 0x10:
                dx = 0
            else:
                dx = struct.unpack_from(">h", g, p)[0]; p += 2
            prev += dx
            xs.append(prev)
        # 读 y 坐标
        ys, prev = [], 0
        for f in flags:
            if f & 0x04:
                dy = g[p]; p += 1
                dy = dy if f & 0x20 else -dy
            elif f & 0x20:
                dy = 0
            else:
                dy = struct.unpack_from(">h", g, p)[0]; p += 2
            prev += dy
            ys.append(prev)

        pts = [(xs[i], ys[i], flags[i] & 0x01) for i in range(n_points)]
        result[gid] = (ends, pts)
    return result


def _hash_glyph(ends, pts):
    """与 Java FontDecoder.hashGlyph 完全一致：逐轮廓逐点拼 x+y+(flags&1)，整体 MD5。"""
    sb = []
    last = 0
    for end_pt in ends:
        for j in range(last, end_pt + 1):
            if j < len(pts):
                x, y, on = pts[j]
                sb.append("{}{}{}".format(x, y, on))
        last = end_pt + 1
    return hashlib.md5("".join(sb).encode()).hexdigest()


def font2map(font_bytes):
    """解析 TTF 字节，返回 {uniXXXX: 轮廓哈希}。"""
    num_tables = struct.unpack_from(">H", font_bytes, 4)[0]
    head = _read_table(font_bytes, "head")
    maxp = _read_table(font_bytes, "maxp")
    if not head or not maxp:
        raise ValueError("TTF 缺 head/maxp 表")
    index_to_loc_format = struct.unpack_from(">h", head, 50)[0]
    glyph_count = struct.unpack_from(">H", maxp, 4)[0]
    loca = _read_table(font_bytes, "loca")
    glyf = _read_table(font_bytes, "glyf")
    cmap = _read_table(font_bytes, "cmap")
    if not loca or not glyf or not cmap:
        raise ValueError("TTF 缺 loca/glyf/cmap 表")

    # 找 Windows Unicode BMP (platform 3, encoding 1) 子表
    sub = None
    n_sub = struct.unpack_from(">H", cmap, 2)[0]
    for i in range(n_sub):
        plat, enc, off = struct.unpack_from(">HHI", cmap, 4 + i * 8)
        if plat == 3 and enc in (1, 10):
            fmt = struct.unpack_from(">H", cmap, off)[0]
            if fmt == 4:
                sub = cmap[off:]
                break
    if sub is None:
        # 退化：找任意 format 4
        for i in range(n_sub):
            plat, enc, off = struct.unpack_from(">HHI", cmap, 4 + i * 8)
            if struct.unpack_from(">H", cmap, off)[0] == 4:
                sub = cmap[off:]
                break
    if sub is None:
        raise ValueError("TTF 没有 cmap format 4 子表")

    code_to_gid = _parse_cmap_format4(sub)
    glyphs = _parse_glyf(glyf, loca, index_to_loc_format, glyph_count)

    out = {}
    for c, gid in code_to_gid.items():
        if gid not in glyphs:
            continue
        ends, pts = glyphs[gid]
        out["uni{:04X}".format(c)] = _hash_glyph(ends, pts)
    return out


def decrypt(font_map, text):
    """把混淆文本还原成真字。"""
    if not text:
        return ""
    hmap = _load_hash_map()
    out = []
    for ch in text:
        h = font_map.get("uni{:04X}".format(ord(ch)))
        name = hmap.get(h.lower()) if h else None
        if (name and len(name) > 3 and name[:3].lower() == "uni"
                and re.fullmatch(r"[0-9A-Fa-f]{4,5}", name[3:])):
            out.append(chr(int(name[3:], 16)))
        else:
            out.append(ch)
    # 康熙部首 → 正常汉字
    return "".join(KX_RADICALS.get(ord(c), c) for c in out)


class FontDecoder:
    """从 HTML 里提取 #cxSecretStyle 的 base64 TTF，构造解码器。"""

    def __init__(self, html):
        m = re.search(r'id=["\']cxSecretStyle["\'][^>]*>(.*?)</style>', html, re.I | re.S)
        if not m:
            # 有些页面把 id 放后面
            m = re.search(r'<style[^>]*id=["\']cxSecretStyle["\'][^>]*>(.*?)</style>',
                          html, re.I | re.S)
        if not m:
            raise ValueError("页面里没有 #cxSecretStyle，可能没有字体混淆")
        b64 = re.search(r"base64,([\w\W]+?)['\"]", m.group(1))
        if not b64:
            raise ValueError("cxSecretStyle 里没有 base64 字体数据")
        raw = b64.group(1).strip()
        data = raw.split("data:")[0] if "data:" in raw else raw
        try:
            font_bytes = base64.b64decode(data)
        except Exception as e:
            raise ValueError("字体 base64 解码失败: {}".format(e))
        self.font_map = font2map(font_bytes)

    def decode(self, text):
        return decrypt(self.font_map, text)
