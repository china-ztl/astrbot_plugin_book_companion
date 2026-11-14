import re

from .store import keyword_terms


ALIASES = (
    ("四分之一波长", "四分之一波长变换器", "λ/4", "quarter-wave", "quarter wave"),
    ("回波损耗", "return loss"),
    ("史密斯圆图", "史密斯图", "smith chart", "smith圆图"),
    ("特性阻抗", "characteristic impedance"),
    ("反射系数", "reflection coefficient"),
    ("驻波比", "vswr", "standing wave ratio"),
    ("散射参数", "s参数", "s-parameters"),
    ("单支节", "单枝节", "single stub", "single-stub"),
)


def rank_notes(message, rows):
    query = message.lower()
    if not query.strip():
        return []
    aliases = [group for group in ALIASES if any(term in query for term in group)]
    terms = [term for term, _ in keyword_terms(query)
             if len(term) >= 3 and term not in {"what", "the", "how", "为什么", "是什么"}]
    identifiers = re.findall(r"(?<![a-z0-9])s[1-9][1-9](?![a-z0-9])", query)
    ranked = []
    for row in rows:
        content = row["summary"].lower()
        score = sum(8 for group in aliases if any(term in content for term in group))
        score += sum(6 for term in identifiers if term in content)
        score += sum(min(len(term), 6) for term in terms if term in content)
        if score >= 4:
            ranked.append((score, row))
    ranked.sort(key=lambda item: -item[0])
    return [row for _, row in ranked[:2]]
