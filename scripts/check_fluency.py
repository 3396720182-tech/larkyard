"""按 docs/fluency.md 比较飞书客户端观察记录。仅读本地 CSV。"""
import argparse
import csv
from collections import Counter, defaultdict
from statistics import median

HEADER = 'source group case kind side outcome feedback_ms body_ms updates_ms done_ms'.split()
SIDES = ('base', 'candidate')


def timings(kind, feedback, body, updates, done):
    """表情只表示收到。以实际进展分段，包含首次等待和收尾。"""
    points = [0, *updates, done]
    if not 0 <= feedback <= done or points != sorted(points) or (updates and updates[0] < feedback):
        raise ValueError('时间顺序有误')
    result = {'feedback': feedback, 'done': done}
    if kind == 'reply':
        if body is None or not feedback <= body <= done:
            raise ValueError('缺少正文或时间顺序有误')
        result['body'] = body
        points.append(body)
        points.sort()
    elif kind != 'stop' or body is not None or updates:
        raise ValueError('停止操作只记录反馈和完成')
    result['gap'] = max(b - a for a, b in zip(points, points[1:]))
    return result


def read_groups(stream):
    reader = csv.reader(stream)
    if next(reader, None) != HEADER:
        raise ValueError('表头应为 ' + ','.join(HEADER))
    groups = defaultdict(dict)
    kinds = {}
    for row in reader:
        try:
            source, group, case, kind, side, outcome, feedback, body, updates, done = row
            if source != 'client' or not group or not case or side not in SIDES:
                raise ValueError('需要客户端记录、分组、配对编号及版本角色')
            if kind not in ('reply', 'stop') or kinds.setdefault(group, kind) != kind:
                raise ValueError('操作类型无效或混组')
            if (case, side) in groups[group]:
                raise ValueError('重复记录')
            times = None
            if outcome == 'ok':
                times = timings(kind, int(feedback), int(body) if body else None,
                                [int(x) for x in updates.split()], int(done))
            groups[group][case, side] = (outcome or 'missing', times)
        except ValueError as exc:
            raise ValueError(f'第 {reader.line_num} 行有误，检查编号、类型和时间字段') from exc
    return groups


def stats(values):
    values = sorted(values)
    # nearest rank，ceil(.95 * n) 等于 n - floor(n / 20)
    return median(values), values[-1 - len(values) // 20], values[-1]


def compare(stream, target):
    groups = read_groups(stream)
    blocked = False
    incomplete = target not in groups
    improved = False
    if incomplete:
        print('缺少目标组')
    for group, records in groups.items():
        cases = {case for case, side in records}
        print(f'{group} 计划配对 {len(cases)}，毫秒 P50/P95/最大')
        summaries = {}
        complete = len(cases) >= 20
        for side in SIDES:
            samples = [records.get((case, side), ('missing', None)) for case in cases]
            counts = Counter(outcome for outcome, times in samples)
            print(side, *(f'{k}={n}' for k, n in sorted(counts.items())))
            if side == 'candidate' and counts.keys() - {'ok', 'missing'}:
                blocked = True
            valid = [times for outcome, times in samples if outcome == 'ok']
            if len(valid) != len(cases):
                complete = False
            if valid:
                summaries[side] = {k: stats(v[k] for v in valid) for k in valid[0]}
                for k, (mid, slow, worst) in summaries[side].items():
                    print(f'  {k} {mid:g}/{slow}/{worst}')
        if not complete:
            incomplete = True
            print('样本不足或配对不完整，仅展示成功样本')
            continue
        base, candidate = (summaries[s] for s in SIDES)
        for k in base:
            if any(new > old for new, old in zip(candidate[k][1:], base[k][1:])):
                print(f'{group} {k} P95 或最大值退步')
                blocked = True
        if group == target:
            improved = candidate['gap'][1] < base['gap'][1]
    if blocked:
        print('未通过')
        return 1
    if incomplete or not improved:
        print('待验证，样本不足或目标组最长无进展时间 P95 未改善')
        return 2
    print('本批对照通过，需复核原始观察和独立复测')
    return 0


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('csv')
    parser.add_argument('--target', required=True, help='预先选定要改善的场景组')
    args = parser.parse_args()
    with open(args.csv, encoding='utf-8-sig', newline='') as data:
        try:
            raise SystemExit(compare(data, args.target))
        except ValueError as exc:
            parser.error(str(exc))
