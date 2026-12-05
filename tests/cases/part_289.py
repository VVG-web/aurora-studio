"""Проверки движка Aurora, часть 289: производительность PSL-границы (RFC 0019, PERF-001).

Здесь то, что измеряется секундами на машине разработчика: `registrable_domain` на
миллионе вызовов обхода. Сети нет, проект не строится.
"""
from __future__ import annotations

import importlib
import sys
import time

from harness import SCRIPTS, test


def _common():
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    return importlib.import_module("aurora_common")


@test
def test_web_psl_million_calls_under_5s(tmp):
    """PERF-001: 1e6 `registrable_domain` на 1000 хостах ≤ 5 с CPU, парсинг PSL внутри замера.

    До правки канонизация хоста (NFC, нижний регистр, IDNA по меткам) шла вне LRU на
    каждый вызов и стоила дороже самого разбора PSL: на этом же замере 14,7 с. Порог
    5 с взят с запасом на медленный CI.
    """
    ac = _common()
    # Ленивое состояние чистим: разбор PSL обязан попасть в замер, как на первом
    # вызове после старта процесса, а не достаться прогретым от соседней проверки.
    ac._PSL = None
    ac._psl_lookup.cache_clear()
    ac._registrable.cache_clear()
    canon = getattr(ac, "_canon_cached", None)
    if canon is not None:
        canon.cache_clear()

    hosts = [f"host{i}.example-{i % 7}.com" for i in range(1000)]
    t0 = time.process_time()
    for i in range(1_000_000):
        ac.registrable_domain(hosts[i % 1000])
    spent = time.process_time() - t0

    assert ac.psl_available(), "PSL не прочитан: замер ничего не измеряет"
    assert spent <= 5.0, f"1e6 вызовов registrable_domain за {spent:.2f} с (лимит 5 с)"
    # Кэш канонизации не должен менять смысл: IPv6 и IDN разбираются как раньше.
    assert ac.registrable_domain("[::1]") == "::1", "IPv6 сломан"
    assert ac.registrable_domain("Хост.РФ") == "xn--n1agdj.xn--p1ai", "IDN сломан"
