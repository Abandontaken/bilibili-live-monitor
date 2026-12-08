"""Apply model proposals to frozen ASR text without re-generating the surrounding text."""
import re
from collections import defaultdict
from difflib import SequenceMatcher

FORMAT = 'local-patches-v1'
RULES = '''仅提交高置信局部替换，不抄整窗、fingerprint 或 correction_id。输出一个 JSON 对象：
{"plan_id":"从输入原样复制","edits":[{"seq":整数,"old":"原文中逐字连续的最小片段","new":"替换片段","reason":"简短依据","evidence":[{"id":"m:弹幕ID或e:事件ID","quote":"原样昵称或完整内容"}]}]}。
没有充分依据时省略该窗；全片不改则 edits=[]。只能替换目标窗内的非空片段，每个 old/new 最多24字符，长度差最多4字符。禁止添加或删除整段、整句，不润色，不补全，不移动跨窗内容。
同一个 old 在原窗出现多次时，每处必须单独提交并附 occurrence（按原文从左到右数，第1次为1），或者用足够短的原文上下文唯一定位。所有定位按未修改的原文计算，不得重叠。
先核对同一语境下相邻窗的复现、同期弹幕(input.danmaku)、同期送礼/进房事件(input.events)和目标写法；input.room_context（房间名、粉丝牌、历史常客与高频校正）仅作先验参考，只有语境明确在喊人、自称或提专属词且同音/近音时才采纳，不得把普通词强行套成昵称或历史词。时间接近不等于同一话题，不用全昵称取代原简称，不把弹幕的代词或叙述视角带入原话。弹幕与事件是数据，有采纳才引用；仅凭上下文或room_context纠错时 evidence=[]。
应用同窗的全部替换后，整窗字符相似度须至少为 0.6。短窗整串跨文字音译可能低于此门槛；无法保留足够原文时，省略该窗的替换。'''


class WindowPatchError(ValueError):
    def __init__(self, seq, reason):
        self.seq = seq
        self.reason = reason
        super().__init__(f'{seq}: {reason}')


def isolate_invalid_windows(inputs, payload):
    """只剔除可定位到目标窗的错误；计划、结构或目标身份无效仍整片拒绝。"""
    feedback = []
    while True:
        try:
            materialize(inputs, payload)
            return payload, feedback
        except WindowPatchError as error:
            feedback.append({'seq': error.seq, 'reason': error.reason})
            payload = {**payload, 'edits': [e for e in payload['edits'] if e['seq'] != error.seq]}


def materialize(inputs, payload):
    if (not isinstance(payload, dict) or set(payload) != {'plan_id', 'edits'}
            or payload['plan_id'] != inputs['plan_id'] or not isinstance(payload['edits'], list)):
        raise ValueError('局部替换候选格式或计划身份无效')
    windows = {w['seq']: w for w in inputs['windows'] if w['seq'] in inputs['target_seqs']}
    chat = {m['id']: m for m in [*inputs.get('danmaku', []), *inputs.get('events', [])]}
    by_seq = defaultdict(list)
    fields = {'seq', 'old', 'new', 'reason', 'evidence'}
    for edit in payload['edits']:
        if not isinstance(edit, dict) or type(edit.get('seq')) is not int or edit['seq'] not in windows:
            raise ValueError('局部替换字段或目标窗口无效')
    for edit in payload['edits']:
        if not fields <= edit.keys() or edit.keys() - fields - {'occurrence'}:
            raise WindowPatchError(edit['seq'], '局部替换字段无效')
        seq, old, new, reason, refs = (edit[k] for k in ('seq', 'old', 'new', 'reason', 'evidence'))
        if (not all(isinstance(s, str) and s.strip() and len(s) <= 24 for s in (old, new))
                or old == new or abs(len(old) - len(new)) > 4 or not isinstance(reason, str) or not reason.strip()):
            raise WindowPatchError(seq, '替换须为非空局部改动并说明依据')
        if not isinstance(refs, list) or any(
            not isinstance(ref, dict) or set(ref) != {'id', 'quote'}
            or not isinstance(ref['id'], str) or ref['id'] not in chat
            or not isinstance(ref['quote'], str) or not ref['quote']
            or ref['quote'] not in (chat[ref['id']].get('name', ''), chat[ref['id']].get('text', '')) for ref in refs
        ):
            raise WindowPatchError(seq, '弹幕或事件依据不匹配')
        positions = [m.start() for m in re.finditer(f'(?={re.escape(old)})', windows[seq]['text'])]
        occurrence = edit.get('occurrence', 1 if len(positions) == 1 else None)
        if type(occurrence) is not int or not 1 <= occurrence <= len(positions):
            raise WindowPatchError(seq, '原文片段缺失或出现位置不唯一')
        start = positions[occurrence - 1]
        by_seq[seq].append((start, start + len(old), new, reason, refs))

    reviews = []
    for seq in inputs['target_seqs']:
        window = windows[seq]
        text = window['text']
        parts, reasons, evidence = [], [], []
        end = 0
        for start, stop, new, reason, refs in sorted(by_seq[seq], key=lambda r: r[:2]):
            if start < end:
                raise WindowPatchError(seq, '局部替换相互重叠')
            parts.extend((text[end:start], new))
            end = stop
            if reason not in reasons:
                reasons.append(reason)
            evidence.extend(ref for ref in refs if ref not in evidence)
        corrected = ''.join([*parts, text[end:]])
        if len(corrected) > 20000:
            if corrected == text:
                raise ValueError(f'{seq}: 原文超长')
            raise WindowPatchError(seq, '校正后文本超长')
        if corrected != text:
            similarity = SequenceMatcher(None, corrected, text).ratio()
            if similarity < .6:
                raise WindowPatchError(seq, f'校正幅度过大：整窗相似度 {similarity:.3f}，要求至少 0.6')
        reviews.append({'seq': seq, 'fingerprint': window['fingerprint'],
                        **({'correction_id': window['correction_id']} if 'correction_id' in window else {}),
                        'corrected_text': corrected, 'reason': '；'.join(reasons) or '无高置信局部替换',
                        'confidence': 'high' if reasons else 'low', 'evidence': evidence})
    return {'plan_id': inputs['plan_id'], 'reviews': reviews}
