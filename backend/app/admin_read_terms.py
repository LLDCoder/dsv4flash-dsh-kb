"""Normalize query terms without changing the source question or its identifiers."""

import re
import unicodedata


_ARABIC_MARKS = re.compile(r'[\u0640\u064b-\u065f\u0670]')
_ARABIC_DIGITS = str.maketrans('٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹', '01234567890123456789')


def routing_text(question):
    return _ARABIC_MARKS.sub('', unicodedata.normalize('NFC', question)).translate(_ARABIC_DIGITS)
