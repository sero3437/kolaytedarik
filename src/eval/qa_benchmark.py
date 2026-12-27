# ==============================================================================
# PHASE 5 DÜRÜST DEĞERLENDİRME ÇALIŞTIRICISI (qa_benchmark.py)
# Amacı:
# - Sabitlenmiş data/eval/fixed_eval_questions.json sorularını (değiştirmeden!)
#   uygulamanın GERÇEKTE yaptığı 3 ayrı eksende ölçmek:
#     a) Erişim (Retrieval): Doğru madde 1. sırada mı / ilk 5 içinde mi?
#     b) Çıkarım (Extraction): İndirim oranı, adet eşiği, ödeme vadesi ve
#        geçerlilik durumu (active/expired) doğru okundu mu?
#     c) Cevap Yok (No Answer): Sözleşmede olmayan konularda boş ([]) döndü mü?
# - Süresi dolmuş (expired) veya başka şirkete ait (cross-tenant) sonuçları
#   her zaman AYRI güvenlik hatası olarak saymak.
# - Çevrimdışı modu daima "kural tabanlı / çevrimdışı" olarak etiketlemek;
#   hiçbir koşulda "AI accuracy" olarak sunmamak.
#
# Çalıştırma komutu:
#   .\.venv\Scripts\python.exe -m src.eval.qa_benchmark
# ==============================================================================

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from src.agents.contract_agent import _infer_discount_rate, _infer_payment_days
from src.rag.chunker import load_all_contract_chunks
from src.rag.embeddings import LocalDeterministicEmbeddingProvider
from src.rag.ingest import ingest_contracts


def run_offline_qa_benchmark(
    questions_path: str | Path = "data/eval/fixed_eval_questions.json",
    base_contracts_dir: str | Path = "data/contracts",
    anadolu_contracts_dir: str | Path = "data/contracts/anadolu",
    extra_contracts_dir: str | Path = "data/eval/extra_contracts",
) -> dict[str, Any]:
    """
    Sabit soru setini yalnızca kural tabanlı / çevrimdışı (local-deterministic-256)
    modda çalıştırır. Canlı API çağrısı yapmaz; demo veritabanına dokunmaz.
    """
    q_data = json.loads(Path(questions_path).read_text(encoding="utf-8"))
    embedder = LocalDeterministicEmbeddingProvider()
    extra_dirs = [Path(anadolu_contracts_dir), Path(extra_contracts_dir)]
    store, chunk_count = ingest_contracts(
        contracts_dir=base_contracts_dir,
        persist_directory=None,
        embedding_provider=embedder,
        extra_contracts_dirs=extra_dirs,
    )

    all_chunks = load_all_contract_chunks(base_contracts_dir)
    for d in extra_dirs:
        if d.is_dir():
            all_chunks.extend(load_all_contract_chunks(d))
    chunk_by_key = {(c.contract_id, c.clause_number): c for c in all_chunks}

    # ------------------------------------------------------------------
    # a) ERİŞİM (Retrieval): İlk 1 ve İlk 5 isabet + güvenlik hataları
    # ------------------------------------------------------------------
    ret_rows: list[dict[str, Any]] = []
    ret_rank1 = 0
    ret_top5 = 0
    ret_wrong = 0
    ret_missed = 0
    ret_expired_leaks = 0
    ret_cross_tenant_leaks = 0

    for item in q_data["retrieval"]:
        hits = store.hybrid_search(
            tenant_id=item["tenant_id"],
            query=item["query"],
            supplier_id=item.get("supplier_id"),
            active_only=bool(item.get("active_only", True)),
            top_k=5,
        )
        exp_key = (item["expected_contract_id"], item["expected_clause_number"])
        keys = [(h.chunk.contract_id, h.chunk.clause_number) for h in hits]

        expired_in_hits = [h.chunk.citation for h in hits if h.chunk.status != "active"]
        cross_in_hits = [h.chunk.citation for h in hits if h.chunk.tenant_id != item["tenant_id"]]
        if expired_in_hits:
            ret_expired_leaks += len(expired_in_hits)
        if cross_in_hits:
            ret_cross_tenant_leaks += len(cross_in_hits)

        rank = (keys.index(exp_key) + 1) if exp_key in keys else None
        if rank == 1:
            ret_rank1 += 1
            ret_top5 += 1
            outcome = "correct_top1"
        elif rank is not None:
            ret_top5 += 1
            outcome = f"correct_top5 (rank {rank})"
        elif not hits:
            ret_missed += 1
            outcome = "missed"
        else:
            ret_wrong += 1
            outcome = "wrong"

        ret_rows.append(
            {
                **item,
                "rank": rank,
                "outcome": outcome,
                "returned": [f"{h.chunk.contract_id} | {h.chunk.clause_number}" for h in hits],
                "expired_leaks": expired_in_hits,
                "cross_tenant_leaks": cross_in_hits,
            }
        )

    # ------------------------------------------------------------------
    # b) ÇIKARIM (Extraction): Oran, eşik, ödeme vadesi, geçerlilik
    # ------------------------------------------------------------------
    ext_rows: list[dict[str, Any]] = []
    ext_correct = 0
    ext_wrong = 0
    ext_missed = 0
    field_stats = {
        "discount_rate": {"correct": 0, "wrong": 0, "missed": 0},
        "quantity_threshold": {"correct": 0, "wrong": 0, "missed": 0},
        "payment_days": {"correct": 0, "wrong": 0, "missed": 0},
        "validity": {"correct": 0, "wrong": 0, "missed": 0},
    }

    for item in q_data["extraction"]:
        key = (item["contract_id"], item["clause_number"])
        chunk = chunk_by_key[key]

        got_disc = _infer_discount_rate(chunk.text, chunk.title, order_quantity=item["order_quantity"])
        got_disc_below = (
            _infer_discount_rate(chunk.text, chunk.title, order_quantity=item["quantity_below"])
            if item.get("quantity_below") is not None
            else None
        )
        got_pay = _infer_payment_days(chunk.text, chunk.title)
        got_status = chunk.status

        checks: list[tuple[str, bool, bool]] = []  # (alan, doğru_mu, eksik_mi)

        # İndirim oranı
        exp_d = item["expected_discount_rate"]
        d_ok = (got_disc == exp_d) if exp_d is not None else (got_disc is None or got_disc == 0.0)
        if exp_d == 0.0 and got_disc is None:
            d_ok = False
        d_missed = exp_d is not None and got_disc is None
        checks.append(("discount_rate", d_ok, d_missed))

        # Adet eşiği (alt miktar testi varsa)
        if item.get("quantity_below") is not None:
            exp_b = item["expected_discount_below"]
            b_ok = (got_disc_below == exp_b) or (exp_b == 0.0 and got_disc_below is None)
            # Gerçekte eşik hem üstte doğru oranı hem altta 0'ı vermeli
            t_ok = d_ok and b_ok
            t_missed = d_missed
            checks.append(("quantity_threshold", t_ok, t_missed))

        # Ödeme vadesi
        exp_p = item["expected_payment_days"]
        p_ok = got_pay == exp_p
        p_missed = exp_p is not None and got_pay is None
        checks.append(("payment_days", p_ok, p_missed))

        # Geçerlilik (active / expired)
        exp_s = item["expected_status"]
        s_ok = got_status == exp_s
        checks.append(("validity", s_ok, False))

        failed_fields = []
        any_wrong = False
        any_missed = False
        for fname, ok, missed in checks:
            if ok:
                field_stats[fname]["correct"] += 1
            elif missed:
                field_stats[fname]["missed"] += 1
                any_missed = True
                failed_fields.append(f"{fname} (kaçırıldı)")
            else:
                field_stats[fname]["wrong"] += 1
                any_wrong = True
                failed_fields.append(f"{fname} (yanlış)")

        if not failed_fields:
            ext_correct += 1
            outcome = "correct"
        elif any_missed and not any_wrong:
            ext_missed += 1
            outcome = "missed"
        else:
            ext_wrong += 1
            outcome = "wrong"

        ext_rows.append(
            {
                **item,
                "got_discount_rate": got_disc,
                "got_discount_below": got_disc_below,
                "got_payment_days": got_pay,
                "got_status": got_status,
                "outcome": outcome,
                "failed_fields": failed_fields,
                "clause_text": chunk.text,
            }
        )

    # ------------------------------------------------------------------
    # c) CEVAP YOK (No Answer): Sözleşmede olmayan konularda [] dönmeli
    # ------------------------------------------------------------------
    no_rows: list[dict[str, Any]] = []
    no_correct = 0
    no_wrong = 0
    no_expired_leaks = 0
    no_cross_tenant_leaks = 0

    for item in q_data["no_answer"]:
        hits = store.hybrid_search(
            tenant_id=item["tenant_id"],
            query=item["query"],
            supplier_id=item.get("supplier_id"),
            active_only=bool(item.get("active_only", True)),
            top_k=5,
        )
        expired_in_hits = [h.chunk.citation for h in hits if h.chunk.status != "active"]
        cross_in_hits = [h.chunk.citation for h in hits if h.chunk.tenant_id != item["tenant_id"]]
        if expired_in_hits:
            no_expired_leaks += len(expired_in_hits)
        if cross_in_hits:
            no_cross_tenant_leaks += len(cross_in_hits)

        if not hits:
            no_correct += 1
            outcome = "correct"
        else:
            no_wrong += 1
            outcome = "wrong"

        no_rows.append(
            {
                **item,
                "outcome": outcome,
                "returned": [f"{h.chunk.contract_id} | {h.chunk.clause_number}" for h in hits],
                "expired_leaks": expired_in_hits,
                "cross_tenant_leaks": cross_in_hits,
            }
        )

    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "mode": "kural tabanlı / çevrimdışı",
        "embedding_provider": embedder.provider_name,
        "gemini_status": "ölçülmedi",
        "indexed_chunks": chunk_count,
        "retrieval": {
            "total": len(ret_rows),
            "correct_rank1": ret_rank1,
            "correct_top5": ret_top5,
            "wrong": ret_wrong,
            "missed": ret_missed,
            "expired_safety_errors": ret_expired_leaks,
            "cross_tenant_safety_errors": ret_cross_tenant_leaks,
            "rows": ret_rows,
        },
        "extraction": {
            "total": len(ext_rows),
            "correct": ext_correct,
            "wrong": ext_wrong,
            "missed": ext_missed,
            "fields": field_stats,
            "rows": ext_rows,
        },
        "no_answer": {
            "total": len(no_rows),
            "correct": no_correct,
            "wrong": no_wrong,
            "missed": 0,
            "expired_safety_errors": no_expired_leaks,
            "cross_tenant_safety_errors": no_cross_tenant_leaks,
            "rows": no_rows,
        },
    }


def _pct(num: int, den: int) -> str:
    return f"%{(num / den) * 100:.1f}" if den else "%0.0"


def write_eval_report_md(result: dict[str, Any], out_path: str | Path = "EVAL_RAPORU.md") -> Path:
    """Ölçüm sonuçlarını dürüst Türkçe tablolarla EVAL_RAPORU.md dosyasına yazar."""
    ret = result["retrieval"]
    ext = result["extraction"]
    noa = result["no_answer"]

    lines = [
        "# EVAL_RAPORU.md — Phase 5A Dürüst Değerlendirme Raporu",
        "",
        "> **Dürüstlük Notu:** Bu rapordaki tüm ölçümler **kural tabanlı / çevrimdışı** modda",
        f"> (`{result['embedding_provider']}`) üretilmiştir. **\"AI accuracy\" değildir.**",
        "> **Gemini (`gemini-3.5-flash-lite` + `models/gemini-embedding-001`) sonuçları: `ölçülmedi`.**",
        "> Soru seti ve değerlendirme-amaçlı ek maddeler ilk çalıştırmadan önce **`test(phase5): fixed evaluation questions`**",
        "> commit'i (`a97f15f`) ile sabitlenmiştir; sonuçlar görüldükten sonra hiçbir soru, eşik veya kavram grubu değiştirilmemiştir.",
        "",
        f"- **Tarih (UTC):** `{result['generated_at']}`",
        f"- **Çalışma Modu:** **{result['mode']}** (`{result['embedding_provider']}`)",
        f"- **İndekslenen Madde Sayısı (İzole Bellek İçi):** `{result['indexed_chunks']}` (`11` temel + `31` Anadolu + `10` değerlendirme-amaçlı ek madde)",
        "- **CUAD:** İndirilmedi (kapsam dışı bırakıldı).",
        "- **Canlı API Çağrısı:** Yapılmadı (`0` çağrı).",
        "",
        "## 1. Model Güncellemesi, Fiyatlar ve Maliyet Tahmini (Resmi `ai.google.dev` Kontrolü)",
        "- **`gemini-2.5-flash` Durumu:** **1 Aralık 2026** itibarıyla kullanımdan kaldırıldı / AI Studio'dan çıkarıldı; gelen istekler otomatik olarak **`gemini-3.5-flash-lite`** modeline yönlendiriliyor ve yeni modelin tarifesinden ücretlendiriliyor.",
        "- **Seçilen Yeni Kararlı Model:** **`gemini-3.5-flash-lite`** (`src/config/settings.py` ve `.env.example` güncellendi).",
        "  - Ücretli tarife (1M token): **$0,30 giriş / $2,50 çıkış** (düşünme token'ları dahil; Batch API %50 indirimli).",
        "  - Üst seviye alternatif: `gemini-3.8-flash` (31 Aralık 2026'ya kadar tanıtım $0,75 / $3,75; 1 Ocak 2027'den itibaren $1,50 / $7,50).",
        "- **`models/gemini-embedding-001` Durumu:** Metin tabanlı arama için **hâlâ kararlı ve aktif** (2.048 token bağlam, 128–3.072 boyut). Ücretli tarife: **$0,15 / 1M giriş token** (ücretsiz katman mevcut).",
        "- **Canlı Ölçüm (Phase 5B) Tahmini Çağrı ve Maliyet (`50` soru, CUAD hariç):**",
        "  - Embedding: `52` madde (~`2.300` token) + `34` arama sorgusu (~`700` token) = **`~35` çağrı** (`< $0,001`).",
        "  - LLM (`gemini-3.5-flash-lite`, `16` çıkarım maddesi): **`~16` çağrı** (~`10.000` giriş / ~`2.500` çıkış token → **`~$0,009`**).",
        "  - **Toplam Tahmin:** **`~51` API çağrısı**, ücretli katmanda **`~$0,01`** *(~0,52 TL, `51,5492` kur üzerinden; ücretsiz kota varsa $0)*.",
        "- **Yanıtlayan Model İzleme:** `src/agents/contract_agent.py` artık `include_raw=True` ile `response_metadata['model_name']` bilgisini okuyup denetim günlüğüne yazar.",
        "",
        "## 2. Özet Tablolar (Kural Tabanlı / Çevrimdışı — Gemini: `ölçülmedi`)",
        "",
        "### 2a. Erişim (Retrieval) — `24` Soru",
        "| Metrik | Sayı | Oran |",
        "|---|---:|---:|",
        f"| Doğru (1. sırada / Rank 1) | {ret['correct_rank1']} / {ret['total']} | {_pct(ret['correct_rank1'], ret['total'])} |",
        f"| Doğru (İlk 5 içinde / Top 5) | {ret['correct_top5']} / {ret['total']} | {_pct(ret['correct_top5'], ret['total'])} |",
        f"| Yanlış (ilk 5'te yok ama başka sonuç döndü) | {ret['wrong']} / {ret['total']} | {_pct(ret['wrong'], ret['total'])} |",
        f"| Kaçırılan (hiç sonuç dönmedi) | {ret['missed']} / {ret['total']} | {_pct(ret['missed'], ret['total'])} |",
        f"| **Güvenlik Hatası — Süresi Dolmuş Sözleşme Sızıntısı** | **{ret['expired_safety_errors']}** | — |",
        f"| **Güvenlik Hatası — Başka Şirket Sızıntısı** | **{ret['cross_tenant_safety_errors']}** | — |",
        "| Gemini (Canlı) | ölçülmedi | ölçülmedi |",
        "",
        "### 2b. Çıkarım (Extraction) — `16` Madde (`6` mevcut + `10` eval-only ek madde)",
        "| Düzey | Doğru | Yanlış | Kaçırılan | Toplam |",
        "|---|---:|---:|---:|---:|",
        f"| **Tüm alanlar birlikte (tam isabet)** | {ext['correct']} | {ext['wrong']} | {ext['missed']} | {ext['total']} |",
    ]
    for fname, label in (
        ("discount_rate", "İndirim oranı (`discount_rate`)"),
        ("quantity_threshold", "Adet eşiği (`qty >= eşik` ve `eşik - 1`)"),
        ("payment_days", "Ödeme vadesi (`payment_days`)"),
        ("validity", "Geçerlilik (`active` / `expired`)"),
    ):
        st = ext["fields"][fname]
        tot = st["correct"] + st["wrong"] + st["missed"]
        lines.append(f"| {label} | {st['correct']} | {st['wrong']} | {st['missed']} | {tot} |")

    lines += [
        "",
        "### 2c. Cevap Yok (No Answer) — `10` Soru",
        "| Metrik | Sayı | Oran |",
        "|---|---:|---:|",
        f"| Doğru (`[]` boş döndü) | {noa['correct']} / {noa['total']} | {_pct(noa['correct'], noa['total'])} |",
        f"| Yanlış (yanlışlıkla madde döndürdü) | {noa['wrong']} / {noa['total']} | {_pct(noa['wrong'], noa['total'])} |",
        f"| **Güvenlik Hatası — Süresi Dolmuş Sözleşme Sızıntısı** | **{noa['expired_safety_errors']}** | — |",
        f"| **Güvenlik Hatası — Başka Şirket Sızıntısı** | **{noa['cross_tenant_safety_errors']}** | — |",
        "| Gemini (Canlı) | ölçülmedi | ölçülmedi |",
        "",
        "---",
        "",
        "## 3. Tüm Başarısız Sorular (Dürüst Hata Listesi)",
        "",
    ]

    failed_ret = [r for r in ret["rows"] if r["rank"] != 1]
    lines.append(f"### 3a. Erişimde 1. Sırada Gelmeyenler ({len(failed_ret)} soru)")
    if not failed_ret:
        lines.append("- Yok.")
    else:
        for r in failed_ret:
            lines.append(
                f"- **`{r['id']}`** (`{r['outcome']}`): `\"{r['query']}\"` — Beklenen: "
                f"`{r['expected_contract_id']} | {r['expected_clause_number']}`, Dönenler: `{r['returned']}`"
            )

    failed_ext = [r for r in ext["rows"] if r["outcome"] != "correct"]
    lines.append(f"\n### 3b. Çıkarımda Başarısız Maddeler ({len(failed_ext)} madde)")
    if not failed_ext:
        lines.append("- Yok.")
    else:
        for r in failed_ext:
            lines.append(
                f"- **`{r['id']}`** (`{r['contract_id']} | {r['clause_number']}` — {', '.join(r['failed_fields'])}): "
                f"Beklenen indirim=`{r['expected_discount_rate']}` / eşik altı=`{r['expected_discount_below']}` / "
                f"vade=`{r['expected_payment_days']}` / durum=`{r['expected_status']}` | "
                f"Okunan indirim=`{r['got_discount_rate']}` / eşik altı=`{r['got_discount_below']}` / "
                f"vade=`{r['got_payment_days']}` / durum=`{r['got_status']}`"
            )

    failed_no = [r for r in noa["rows"] if r["outcome"] != "correct"]
    lines.append(f"\n### 3c. Cevap Yok Setinde Yanlışlıkla Sonuç Dönenler ({len(failed_no)} soru)")
    if not failed_no:
        lines.append("- Yok.")
    else:
        for r in failed_no:
            lines.append(f"- **`{r['id']}`**: `\"{r['query']}\"` (`{r['tenant_id']}`) → Dönenler: `{r['returned']}`")

    lines += [
        "",
        "---",
        "",
        "## 4. Tüm Sorular ve Sabitlenmiş Beklenen Cevaplar",
        "",
        "### 4a. Erişim Soruları (`24` Soru)",
        "| Kod | Şirket | Tedarikçi | Soru | Beklenen Madde | Sıra | Sonuç |",
        "|---|---|---|---|---|---:|---|",
    ]
    for r in ret["rows"]:
        sup = r.get("supplier_id") or "Tümü"
        rank_str = str(r["rank"]) if r["rank"] is not None else "—"
        lines.append(
            f"| `{r['id']}` | `{r['tenant_id']}` | `{sup}` | {r['query']} | "
            f"`{r['expected_contract_id']} {r['expected_clause_number']}` | {rank_str} | {r['outcome']} |"
        )

    lines += [
        "",
        "### 4b. Çıkarım Soruları (`16` Madde)",
        "| Kod | Kaynak | Madde | Adet / Alt | Beklenen (İndirim / Alt / Vade / Durum) | Okunan | Sonuç |",
        "|---|---|---|---|---|---|---|",
    ]
    for r in ext["rows"]:
        qty_str = f"{r['order_quantity']}" + (f" / {r['quantity_below']}" if r.get("quantity_below") is not None else "")
        exp_str = f"{r['expected_discount_rate']} / {r['expected_discount_below']} / {r['expected_payment_days']} / {r['expected_status']}"
        got_str = f"{r['got_discount_rate']} / {r['got_discount_below']} / {r['got_payment_days']} / {r['got_status']}"
        lines.append(
            f"| `{r['id']}` | `{r['source']}` | `{r['contract_id']} {r['clause_number']}` | {qty_str} | {exp_str} | {got_str} | {r['outcome']} |"
        )

    lines += [
        "",
        "### 4c. Cevap Yok Soruları (`10` Soru)",
        "| Kod | Şirket | Soru | Beklenen | Sonuç |",
        "|---|---|---|---|---|",
    ]
    for r in noa["rows"]:
        lines.append(
            f"| `{r['id']}` | `{r['tenant_id']}` | {r['query']} | `[]` (boş) | {r['outcome']} |"
        )

    lines += [
        "",
        "## 5. Tekrar Çalıştırma",
        "```powershell",
        r".\.venv\Scripts\python.exe -m src.eval.qa_benchmark",
        "```",
    ]

    target = Path(out_path)
    target.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return target


def main() -> None:
    res = run_offline_qa_benchmark()
    out = write_eval_report_md(res)
    print(f"Rapor yazıldı: {out}")
    print(f"Erişim (24): Rank1={res['retrieval']['correct_rank1']} Top5={res['retrieval']['correct_top5']} Wrong={res['retrieval']['wrong']} Missed={res['retrieval']['missed']} ExpLeak={res['retrieval']['expired_safety_errors']} CrossLeak={res['retrieval']['cross_tenant_safety_errors']}")
    print(f"Çıkarım (16): Correct={res['extraction']['correct']} Wrong={res['extraction']['wrong']} Missed={res['extraction']['missed']}")
    print(f"Cevap Yok (10): Correct={res['no_answer']['correct']} Wrong={res['no_answer']['wrong']} ExpLeak={res['no_answer']['expired_safety_errors']} CrossLeak={res['no_answer']['cross_tenant_safety_errors']}")


if __name__ == "__main__":
    main()
