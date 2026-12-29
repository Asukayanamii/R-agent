"""可移除的本地 TF-IDF 稀疏向量。只计算当前会话的候选，不保留跨请求索引。"""

import math
import re
from collections import Counter


def features(text):
    counts = Counter()
    for token in re.findall(r"[a-z0-9_]+|[\u3400-\u9fff]+", text.casefold()):
        width = 3 if token.isascii() else 2
        if len(token) < width:
            counts[token] += 1
        else:
            counts.update(token[i : i + width] for i in range(len(token) - width + 1))
    return counts


class Vectors:
    def similarities(self, rows, query):
        target = features(query)
        if not target:
            return {}
        docs = {ref: features(raw + " " + summary) for ref, raw, summary in rows}
        df = Counter(k for words in docs.values() for k in words)

        def normalized(counts):
            weights = {
                k: (1 + math.log(n)) * (1 + math.log((1 + len(docs)) / (1 + df[k])))
                for k, n in counts.items()
            }
            norm = math.sqrt(sum(v * v for v in weights.values())) or 1
            return {k: v / norm for k, v in weights.items()}

        unit = normalized(target)
        result = {}
        for ref, counts in docs.items():
            if counts.keys().isdisjoint(unit):
                continue
            doc = normalized(counts)
            score = sum(value * doc.get(k, 0) for k, value in unit.items())
            if score >= 0.08:
                result[ref] = min(1.0, score)
        return result


def apply(ctx):
    ctx.provide("memory_vectors", Vectors())


plugin = dict(name="preset/memory_vectors", apply=apply)
