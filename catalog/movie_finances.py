import re


def movie_amount(value):
    # TheTVDB может передать сумму строкой. Принимаем целые суммы и запись в долларах
    # с разделителями тысяч. Ноль и отсутствующие значения не показываем как реальные суммы.
    # TheTVDB may return a string. Accept whole amounts and dollar amounts with thousands
    # separators. Treat zero and missing values as unknown.
    if isinstance(value, str):
        match = re.fullmatch(
            r"(?:US\$\s*|\$\s*|USD\s+)?([0-9]{1,19}|[0-9]{1,3}(?:,[0-9]{3}){1,6})(?:\.0{1,2})?",
            value.strip(),
        )
        value = int(match[1].replace(",", "")) if match else None
    if type(value) is int and 0 < value <= 2**63 - 1:
        return value
    return None
