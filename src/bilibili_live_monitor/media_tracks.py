"""仅恢复两个尾随空轨的已完成 Matroska；媒体块从不重新封装。"""
import hashlib
import json
import re
import shutil
import subprocess
import zlib
from collections import Counter


class UnprovenLayout(ValueError):
    pass


def _read(src, size):
    data = src.read(size)
    if len(data) != size:
        raise UnprovenLayout('Matroska 元素提前结束')
    return data


def _packet_scan(path, run, *, payload_digest=None):
    from .archive_policy import decode_error, execution_error

    # Disable probing/codec parsers, NOT container diagnostics. No seeking,
    # stream selection, frame limit or discardcorrupt: account for every packet.
    args = ['ffprobe', '-v', 'warning', '-nofind_stream_info', '-fflags', '+noparse+nofillin',
            '-err_detect', 'crccheck',
            '-threads', '1', '-show_packets', '-show_streams', '-show_data_hash', 'sha256',
            '-show_entries', 'stream=index,codec_type,codec_name,time_base,extradata_hash:stream_tags=:'
            'packet=stream_index,pts,dts,duration,size,flags,data_hash:packet_side_data',
            '-of', 'json', str(path)]
    try:
        result = run(args)
    except subprocess.CalledProcessError as error:
        if (error.returncode < 0 or execution_error(error)
                or not (b'[matroska,webm @' in (error.stderr or b'') or decode_error(error))):
            raise
        raise UnprovenLayout('Matroska 包扫描失败：' + error.stderr.decode(errors='replace')[:400]) from error
    if result.stderr:
        error = subprocess.CalledProcessError(0, args, stderr=result.stderr)
        if execution_error(error):
            raise error
        raise UnprovenLayout('Matroska 包扫描有诊断：' + result.stderr.decode(errors='replace')[:400])
    try:
        info = json.loads(result.stdout)
        streams = info['streams']
        counts = Counter()
        digest = hashlib.sha256()
        for packet in info['packets']:
            index = packet['stream_index']
            side_data = packet.get('side_data_list', [])
            if (index not in range(len(streams)) or int(packet['size']) <= 0
                    or 'C' in packet['flags'] or 'D' in packet['flags']
                    or not isinstance(packet.get('pts'), int)
                    or any(d.get('side_data_type') != 'Skip Samples'
                           or not all(isinstance(d.get(key), int) for key in ('skip_samples', 'discard_padding'))
                           for d in side_data)
                    or not re.fullmatch(r'SHA256:[0-9a-f]{64}', packet['data_hash'])):
                raise UnprovenLayout('包索引、时间戳、标记或数据不明确')
            counts[index] += 1
            digest.update(json.dumps(packet, sort_keys=True).encode() + b'\n')
            if payload_digest is not None:
                payload_digest.update(bytes([index]) + bytes.fromhex(packet['data_hash'][7:]))
        return streams, counts, digest.hexdigest()
    except (KeyError, TypeError, ValueError) as error:
        if isinstance(error, UnprovenLayout):
            raise
        raise UnprovenLayout('包扫描输出不完整') from error


def _elements(src, end):
    """逐个检查有限长度元素；遍历包边界，不把大块媒体读进 Python。"""
    def vint(limit, *, identifier=False):
        first = _read(src, 1)
        if not first[0]:
            raise UnprovenLayout('EBML 元素头不完整')
        width = 9 - first[0].bit_length()
        if width > limit or src.tell() + width - 1 > end:
            raise UnprovenLayout('EBML 元素头越界')
        value = int.from_bytes(first + _read(src, width - 1), 'big')
        if not identifier:
            mask = (1 << (7 * width)) - 1
            value &= mask
            if value == mask:
                raise UnprovenLayout('不支持未知长度的 EBML 元素')
        return value

    while src.tell() < end:
        start = src.tell()
        ident = vint(4, identifier=True)
        size = vint(8)
        payload = src.tell()
        finish = payload + size
        if finish > end:
            raise UnprovenLayout('EBML 元素越过父级或文件边界')
        yield ident, start, payload, finish
        src.seek(finish)


def _tracks(src, end):
    entries, crc, known_uids = [], [], set()
    for ident, start, payload, finish in _elements(src, end):
        if ident == 0xbf and finish - payload == 4:
            crc.append((start, finish, ident))
        elif ident == 0xae:
            number, kind, uid = [], [], []
            for field, _, pos, stop in _elements(src, finish):
                if field in (0xd7, 0x83):
                    if stop - pos != 1:
                        raise UnprovenLayout('轨道编号或类型超出支持范围')
                    (number if field == 0xd7 else kind).append(_read(src, 1)[0])
                elif field == 0x73c5:
                    if not 1 <= stop - pos <= 8:
                        raise UnprovenLayout('轨道 UID 无效')
                    uid.append(int.from_bytes(_read(src, stop - pos), 'big'))
            if (number != [len(entries) + 1] or kind != [1 if len(entries) % 2 == 0 else 2]
                    or len(uid) != 1 or not uid[0] or uid[0] in known_uids):
                raise UnprovenLayout('轨道编号/类型无法与解复用索引唯一对应')
            known_uids.add(uid[0])
            entries.append((start, finish, ident))
        elif ident != 0xec:
            raise UnprovenLayout('无法证明 Tracks 元素布局')
    if len(entries) != 4 or len(crc) > 1:
        raise UnprovenLayout('Tracks 声明不唯一')
    return entries[2:] + crc


def _cluster_counts(src, end, counts, *, payload_digest=None):
    def count_block(payload, finish):
        if finish - payload <= 4:
            raise UnprovenLayout('媒体块缺少包数据')
        track, _, _, flags = _read(src, 4)
        if track not in (0x81, 0x82, 0x83, 0x84) or flags & 0x06:
            raise UnprovenLayout('媒体块轨道编号未知或存在分包')
        counts[track - 0x81] += 1
        if payload_digest is not None:
            size = finish - src.tell()
            if size > 16 * 1024 * 1024 or track not in (0x81, 0x82):
                raise UnprovenLayout('AV 包大小或所属轨道超出修复范围')
            payload_digest.update(bytes([track - 0x81]) + hashlib.sha256(_read(src, size)).digest())

    for ident, _, payload, finish in _elements(src, end):
        if ident == 0xa3:
            count_block(payload, finish)
        elif ident == 0xa0:
            fields = set()
            for field, _, start, stop in _elements(src, finish):
                if field in fields or field not in (0xa1, 0x9b, 0x75a2):  # Block、Duration、DiscardPadding
                    raise UnprovenLayout('BlockGroup 含不支持或重复的字段')
                fields.add(field)
                if field == 0xa1:
                    count_block(start, stop)
                elif not 1 <= stop - start <= 8:
                    raise UnprovenLayout('BlockGroup 时间字段无效')
            if 0xa1 not in fields:
                raise UnprovenLayout('BlockGroup 缺少媒体块')
        elif ident not in (0xe7, 0xa7, 0xab, 0xbf, 0xec):
            raise UnprovenLayout('Cluster 含不支持的媒体块或元素')


def _structure(path, size):
    """交叉核对物理包数，不能把 demux 提前结束当成空轨。"""
    patches, counts, top = [], Counter(), []
    with path.open('rb') as src:
        for ident, _, _, end in _elements(src, size):
            top.append(ident)
            if ident != 0x18538067:
                continue
            seen_info, seen_tracks, seen_crc = False, False, False
            for child, start, payload, finish in _elements(src, end):
                if child == 0x1549a966 and not seen_info:
                    seen_info = True
                elif child == 0x1654ae6b and not seen_tracks and finish <= 65536:
                    patches += _tracks(src, finish)
                    seen_tracks = True
                elif child == 0x1f43b675 and seen_tracks:
                    _cluster_counts(src, finish, counts)
                elif child == 0xbf and finish - payload == 4 and not seen_crc:
                    patches.append((start, finish, child))
                    seen_crc = True
                elif child in (0x114d9b74, 0x1c53bb6b, 0x1254c367):
                    # 私有副本不保留可能引用移除轨道的索引/标签；Info 和所有媒体块不变。
                    patches.append((start, finish, child))
                elif child != 0xec:
                    raise UnprovenLayout('Segment 含不支持或重复的元素')
            if not seen_info or not seen_tracks:
                raise UnprovenLayout('Segment 缺少 Info 或 Tracks')
    if top != [0x1a45dfa3, 0x18538067] or not patches or set(counts) != {0, 1}:
        raise UnprovenLayout('未能在完整容器内证明仅首对有包')
    return patches, counts


def prove(path, size, run):
    streams, counts, digest = _packet_scan(path, run)
    if ([(s.get('index'), s.get('codec_name'), s.get('codec_type')) for s in streams]
            != [(0, 'h264', 'video'), (1, 'aac', 'audio'), (2, 'h264', 'video'), (3, 'aac', 'audio')]
            or set(counts) != {0, 1} or any(not s.get('extradata_hash') or not s.get('time_base') for s in streams[:2])):
        raise UnprovenLayout('未能证明尾随 H264/AAC 双轨为空')
    patches, physical_counts = _structure(path, size)
    if physical_counts != counts:
        raise UnprovenLayout('媒体块数与解复用包数不符')
    return {'void_offsets': patches, 'packet_counts': [counts[i] for i in range(4)],
            'packet_sha256': digest, 'retained_streams': streams[:2]}


# 录制器的固定长度覆盖：48 kHz 的第二个采样率字段写进了 AAC TrackEntry 尾部。
# ASC 本体未被覆盖。修复只恢复元素边界，覆盖范围内的可选字段改为 Void。
_AAC_AUDIO = bytes.fromhex('e1919f8102b58840e7700000000000')
_AAC_OVERWRITE = bytes.fromhex('78b58840e7700000000000')
_AAC_ASC = bytes.fromhex('119056e500')  # AAC-LC，48 kHz，双声道


def aac_header_patch(path, size):
    """只接受已知覆盖指纹且校验和有效的两轨声道头；不靠字节搜索定位。"""
    with path.open('rb') as src:
        try:
            top = _elements(src, size)
            if next(top)[0] != 0x1a45dfa3:
                return None
            ident, _, _, end = next(top)
            if ident != 0x18538067 or end != size:
                return None
            for ident, _, start, stop in _elements(src, end):
                if stop > 65536:
                    break
                if ident != 0x1654ae6b:
                    continue
                entries = list(_elements(src, stop))
                if [e[0] for e in entries] != [0xbf, 0xae, 0xae]:
                    return None
                _, _, crc, body = entries[0]
                if body - crc != 4:
                    return None
                src.seek(crc)
                if int.from_bytes(_read(src, 4), 'little') != zlib.crc32(_read(src, stop - body)):
                    return None
                for number, entry in enumerate(entries[1:], 1):
                    _, _, pos, finish = entry
                    src.seek(pos)
                    fields = {}
                    for field, i, a, b in _elements(src, finish):
                        if field in (0xd7, 0x83, 0x86):
                            if field in fields or b - a > 32:
                                return None
                            fields[field] = _read(src, b - a)
                        if number == 2 and field == 0xe1:
                            src.seek(i)
                            if _read(src, finish - i) != _AAC_AUDIO + _AAC_OVERWRITE + _AAC_ASC:
                                return None
                            prefix = _AAC_AUDIO[:1] + b'\x8d' + _AAC_AUDIO[2:]
                            # Audio's declared body extends four bytes into the overlap.
                            # Keep Channels + SamplingFrequency (13 bytes); the next 8
                            # bytes are Void; 63a2 85 restores the surviving ASC boundary.
                            repaired = prefix + b'\xec\x86' + b'\x00' * 6 + b'\x63\xa2\x85' + _AAC_ASC
                            if fields != {0xd7: b'\x02', 0x83: b'\x02', 0x86: b'A_AAC'} or len(repaired) != finish - i:
                                return None
                            src.seek(body)
                            crc_after = zlib.crc32(_read(src, i - body) + repaired)
                            return ((crc, crc_after.to_bytes(4, 'little')), (i, repaired))
                    if number == 1 and fields != {0xd7: b'\x01', 0x83: b'\x01', 0x86: b'V_MPEG4/ISO/AVC'}:
                        return None
        except (UnprovenLayout, StopIteration):
            return None
    return None


def aac_header_copy(source, target, patches, run):
    size = source.stat().st_size
    counts, physical = Counter(), hashlib.sha256()
    with source.open('rb') as src:
        top = _elements(src, size)
        if next(top, (None,))[0] != 0x1a45dfa3:
            raise UnprovenLayout('EBML 头在准备期间发生变化')
        element, _, _, end = next(top, (None, None, None, None))
        if element != 0x18538067 or end != size:
            raise UnprovenLayout('Segment 在准备期间发生变化')
        headers = set()
        for element, _, _, finish in _elements(src, end):
            if element in (0x1549a966, 0x1654ae6b) and element not in headers and not counts:
                headers.add(element)
            elif element == 0x1f43b675 and len(headers) == 2:
                _cluster_counts(src, finish, counts, payload_digest=physical)
            elif element not in (0x114d9b74, 0x1254c367, 0x1c53bb6b, 0xec):
                raise UnprovenLayout('Segment 含不支持的非媒体元素')
        src.seek(0)
        with target.open('xb') as dst:
            shutil.copyfileobj(src, dst, 1024 * 1024)
            for offset, data in patches:
                dst.seek(offset)
                dst.write(data)
    demux = hashlib.sha256()
    streams, observed, digest = _packet_scan(target, run, payload_digest=demux)
    if (set(counts) != {0, 1} or observed != counts or physical.digest() != demux.digest()
            or [(s.get('codec_type'), s.get('codec_name')) for s in streams] != [('video', 'h264'), ('audio', 'aac')]
            or streams[1].get('extradata_hash') != 'SHA256:' + hashlib.sha256(_AAC_ASC).hexdigest()):
        raise UnprovenLayout('修复后的 AAC 轨道或有序包内容和物理媒体块不符')
    return {'kind': 'aac_track_header_overlap_v1', 'packet_counts': [counts[i] for i in range(2)],
            'packet_sha256': digest, 'physical_payload_sha256': physical.hexdigest(),
            'retained_streams': streams}


def _void_header(length):
    for width in range(1, 9):
        size = length - 1 - width
        if 0 <= size < (1 << (width * 7)) - 1:
            return b'\xec' + ((1 << (width * 7)) | size).to_bytes(width, 'big')
    raise UnprovenLayout('无法等长替换空轨相关元素')


def copy(source, target, proof, run):
    with source.open('rb') as src, target.open('xb') as dst:
        shutil.copyfileobj(src, dst, 1024 * 1024)
        for start, end, ident in proof['void_offsets']:
            src.seek(start)
            width = (ident.bit_length() + 7) // 8
            if int.from_bytes(src.read(width), 'big') != ident:
                raise UnprovenLayout('原片轨道元素发生变化')
            dst.seek(start)
            dst.write(_void_header(end - start))
    verify(target, proof, run, check_extradata=True)


def verify(path, proof, run, *, check_extradata=False):
    streams, counts, digest = _packet_scan(path, run)
    expected = proof['retained_streams']
    if not check_extradata and streams:
        # Only the existing SPS/PPS repair may alter extradata, and only for video.
        streams[0].pop('extradata_hash', None)
        expected = [{k: v for k, v in expected[0].items() if k != 'extradata_hash'}, expected[1]]
    if (streams != expected or counts != Counter({i: n for i, n in enumerate(proof['packet_counts']) if n})
            or digest != proof['packet_sha256']):
        raise UnprovenLayout('副本的轨道、包内容、顺序或时间戳发生变化')
