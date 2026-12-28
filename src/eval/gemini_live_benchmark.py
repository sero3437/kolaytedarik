# ==============================================================================
# PHASE 5B CANLI GEMINI DEĞERLENDİRME ÇALIŞTIRICISI (gemini_live_benchmark.py)
# Amacı:
# - Sabitlenmiş data/eval/fixed_eval_questions.json (a97f15f) sorularını
#   Gemini (gemini-3.5-flash-lite + models/gemini-embedding-001) ile
#   YALNIZCA BİR KEZ çalıştırmak.
# - Katı bütçe koruması: toplam en fazla 65 canlı çağrı ve en fazla $0,05.
# - API anahtarını ASLA yazdırmamak, loglamamak veya çıktı JSON'una yazmamak.
# - Kota/ağ hatalarını yanlış cevaplardan ayrı raporlamak.
# - Çıkarımı aynı ham yanıtlardan İKİ KEZ ölçmek:
#     1) Ham Gemini çıktısı (doğrulayıcı öncesi)
#     2) Doğrulayıcı sonrası (canlı guardrail)
#     + Doğrulayıcının yanlışlıkla reddettiği doğru cevapları ayrıca saymak.
# ==============================================================================

import json
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from langchain_core.messages import HumanMessage, SystemMessage

from src.agents.contract_agent import (
    ContractExtractionOutput,
    _live_text_supports_discount,
    _live_text_supports_payment_days,
)
from src.config.llm_factory import _sanitize_error_message, get_llm
from src.config.settings import get_settings
from src.rag.chunker import load_all_contract_chunks
from src.rag.embeddings import GeminiEmbeddingProvider
from src.rag.store import ChromaHybridContractStore

MAX_TOTAL_LIVE_CALLS = 65
MAX_TOTAL_COST_USD = 0.05
PRIOR_CONNECTION_TEST_CALLS = 2  # Aynı oturumdaki 2 bağlantı test çağrısı dahil

# Resmi ücretli tarife (ai.google.dev, Aralık 2026):
# gemini-3.5-flash-lite: $0.30 / 1M giriş, $2.50 / 1M çıkış
# models/gemini-embedding-001: $0.15 / 1M giriş
LLM_IN_USD_PER_1M = 0.30
LLM_OUT_USD_PER_1M = 2.50
EMB_IN_USD_PER_1M = 0.15

QUERY_SLEEP_SECONDS = 0.8
LLM_SLEEP_SECONDS = 4.5  # Ücretsiz katman 15 RPM sınırı altında güvenli bekleme


def _safe_err(exc: Exception, secret: str) -> str:
    txt = _sanitize_error_message(exc)
    if secret and len(secret) > 4:
        txt = txt.replace(secret, "REDACTED")
    return txt[:240]


def _classify_error(exc: Exception) -> str:
    msg = f"{type(exc).__name__} {exc}".lower()
    if any(t in msg for t in ("429", "quota", "resource_exhausted", "resourceexhausted", "rate limit", "ratelimit")):
        return "quota_error"
    return "network_error"


def _estimate_cost(emb_in_tokens: int, llm_in_tokens: int, llm_out_tokens: int) -> float:
    return (
        (emb_in_tokens / 1_000_000.0) * EMB_IN_USD_PER_1M
        + (llm_in_tokens / 1_000_000.0) * LLM_IN_USD_PER_1M
        + (llm_out_tokens / 1_000_000.0) * LLM_OUT_USD_PER_1M
    )


def _invoke_extraction_once(
    llm: Any,
    chunk: Any,
    order_quantity: int,
    secret: str,
) -> dict[str, Any]:
    """Tek bir sözleşme maddesi için canlı LLM çıkarımı yapar; ham yanıtı ve gerçek model adını döndürür."""
    system_prompt = (
        "Sen kurumsal satın alma sözleşme analisti bir ajansın. "
        "SADECE verilen sözleşme maddesindeki bilgileri kullan. "
        "Asla dışarıdan bilgi veya uydurma oran/vade ekleme. "
        "Verilen sipariş miktarına (order_quantity) göre uygulanacak discount_rate yüzdesini "
        "(0-100; eşik sağlanmıyorsa 0.0, maddede indirim konusu yoksa null) ve varsa "
        "payment_terms_days (gün tam sayısı; yoksa null) alanını doldur. "
        f"Her ContractClause öğesinde 'citation' alanını '{chunk.citation}' ve "
        f"'tenant_id' alanını '{chunk.tenant_id}' olarak doldur."
    )
    user_prompt = (
        f"SİPARİŞ MİKTARI: {order_quantity} adet\n"
        f"KAYNAK: {chunk.citation}\n"
        f"TEDARİKÇİ_ID: {chunk.supplier_id} | SÖZLEŞME_ID: {chunk.contract_id} | MADDE: {chunk.clause_number}\n"
        f"METİN: {chunk.text}"
    )
    try:
        structured = llm.with_structured_output(ContractExtractionOutput, include_raw=True)
        wrapped = structured.invoke([SystemMessage(content=system_prompt), HumanMessage(content=user_prompt)])
        parsed = wrapped.get("parsed") if isinstance(wrapped, dict) else wrapped
        raw_msg = wrapped.get("raw") if isinstance(wrapped, dict) else None
        meta = getattr(raw_msg, "response_metadata", None) or {}
        usage = getattr(raw_msg, "usage_metadata", None) or {}
        responding_model = meta.get("model_name") or meta.get("model") or getattr(llm, "model", None)

        in_tok = int(usage.get("input_tokens") or max(1, (len(system_prompt) + len(user_prompt)) // 4))
        out_tok = int(usage.get("output_tokens") or 80)

        if parsed is None or not getattr(parsed, "clauses", None):
            return {
                "error_type": None,
                "error_message": None,
                "responding_model": responding_model,
                "input_tokens": in_tok,
                "output_tokens": out_tok,
                "raw_discount_rate": None,
                "raw_payment_days": None,
                "raw_summary": None,
                "raw_clause_count": 0,
            }
        cl = parsed.clauses[0]
        return {
            "error_type": None,
            "error_message": None,
            "responding_model": responding_model,
            "input_tokens": in_tok,
            "output_tokens": out_tok,
            "raw_discount_rate": cl.discount_rate,
            "raw_payment_days": cl.payment_terms_days,
            "raw_summary": cl.summary,
            "raw_clause_count": len(parsed.clauses),
        }
    except Exception as exc:
        return {
            "error_type": _classify_error(exc),
            "error_message": _safe_err(exc, secret),
            "responding_model": None,
            "input_tokens": 0,
            "output_tokens": 0,
            "raw_discount_rate": None,
            "raw_payment_days": None,
            "raw_summary": None,
            "raw_clause_count": 0,
        }


def _evaluate_extraction_row(
    item: dict[str, Any],
    chunk: Any,
    got_disc: Optional[float],
    got_disc_below: Optional[float],
    got_pay: Optional[int],
    got_status: str,
) -> tuple[str, list[tuple[str, bool, bool]], list[str]]:
    checks: list[tuple[str, bool, bool]] = []
    exp_d = item["expected_discount_rate"]
    if exp_d is None:
        d_ok = got_disc is None or got_disc == 0.0
    else:
        d_ok = got_disc is not None and round(float(got_disc), 4) == round(float(exp_d), 4)
    d_missed = exp_d is not None and got_disc is None
    checks.append(("discount_rate", d_ok, d_missed))

    if item.get("quantity_below") is not None:
        exp_b = item["expected_discount_below"]
        b_ok = (got_disc_below == exp_b) or (exp_b == 0.0 and got_disc_below is None)
        t_ok = d_ok and b_ok
        checks.append(("quantity_threshold", t_ok, d_missed))

    exp_p = item["expected_payment_days"]
    p_ok = got_pay == exp_p
    p_missed = exp_p is not None and got_pay is None
    checks.append(("payment_days", p_ok, p_missed))

    exp_s = item["expected_status"]
    s_ok = got_status == exp_s
    checks.append(("validity", s_ok, False))

    failed_fields: list[str] = []
    any_wrong = False
    any_missed = False
    for fname, ok, missed in checks:
        if not ok:
            if missed:
                any_missed = True
                failed_fields.append(f"{fname} (kaçırıldı)")
            else:
                any_wrong = True
                failed_fields.append(f"{fname} (yanlış)")

    if not failed_fields:
        return "correct", checks, failed_fields
    if any_missed and not any_wrong:
        return "missed", checks, failed_fields
    return "wrong", checks, failed_fields


def run_gemini_live_benchmark(
    questions_path: str = "data/eval/fixed_eval_questions.json",
    raw_out_path: str = "data/eval/gemini_live_raw_results.json",
) -> dict[str, Any]:
    cfg = get_settings()
    secret = cfg.gemini_api_key or ""
    if not secret or secret.startswith("your_"):
        raise RuntimeError("GEMINI_API_KEY tanımlı değil.")

    q_data = json.loads(Path(questions_path).read_text(encoding="utf-8"))
    all_chunks = (
        load_all_contract_chunks("data/contracts")
        + load_all_contract_chunks("data/contracts/anadolu")
        + load_all_contract_chunks("data/eval/extra_contracts")
    )
    chunk_by_key = {(c.contract_id, c.clause_number): c for c in all_chunks}

    calls_made = PRIOR_CONNECTION_TEST_CALLS
    emb_in_tokens = 10  # bağlantı testi embedding
    llm_in_tokens = 8   # bağlantı testi LLM
    llm_out_tokens = 1  # bağlantı testi LLM

    def _guard_budget(next_calls: int = 1, est_extra_usd: float = 0.0) -> None:
        est_usd = _estimate_cost(emb_in_tokens, llm_in_tokens, llm_out_tokens) + est_extra_usd
        if calls_made + next_calls > MAX_TOTAL_LIVE_CALLS:
            raise RuntimeError(f"Çağrı sınırı aşılacak ({calls_made + next_calls} > {MAX_TOTAL_LIVE_CALLS}); durduruldu.")
        if est_usd > MAX_TOTAL_COST_USD:
            raise RuntimeError(f"Maliyet sınırı aşılacak (${est_usd:.5f} > ${MAX_TOTAL_COST_USD}); durduruldu.")

    embedder = GeminiEmbeddingProvider(
        api_key=secret,
        model_name=cfg.gemini_embedding_model,
        timeout_seconds=12.0,
    )
    llm = get_llm(cfg, temperature=0.0)

    # 1) 52 maddeyi tek toplu çağrıyla indeksle (bellek içi ChromaDB — ana DB/indekse dokunma)
    _guard_budget(1, est_extra_usd=0.001)
    print(f"[1/4] 52 madde toplu indeksleniyor... (çağrı={calls_made + 1})", flush=True)
    store = ChromaHybridContractStore(
        embedding_provider=embedder,
        persist_directory=None,
        collection_name="eval_phase5b_gemini_live",
    )
    calls_made += 1
    emb_in_tokens += sum(max(1, len(c.text) // 4) for c in all_chunks)
    try:
        store.upsert_chunks(all_chunks)
    except Exception as exc:
        raise RuntimeError(f"Toplu indeksleme başarısız ({_classify_error(exc)}): {_safe_err(exc, secret)}") from exc

    # 2) Erişim (24 soru)
    print("[2/4] 24 erişim sorusu çalıştırılıyor...", flush=True)
    ret_rows: list[dict[str, Any]] = []
    ret_rank1 = ret_top5 = ret_wrong = ret_missed = ret_api_err = 0
    ret_exp_leak = ret_cross_leak = 0
    for item in q_data["retrieval"]:
        _guard_budget(1)
        time.sleep(QUERY_SLEEP_SECONDS)
        calls_made += 1
        emb_in_tokens += max(1, len(item["query"]) // 4)
        try:
            hits = store.hybrid_search(
                tenant_id=item["tenant_id"],
                query=item["query"],
                supplier_id=item.get("supplier_id"),
                active_only=bool(item.get("active_only", True)),
                top_k=5,
            )
            exp_key = (item["expected_contract_id"], item["expected_clause_number"])
            keys = [(h.chunk.contract_id, h.chunk.clause_number) for h in hits]
            exp_in = [h.chunk.citation for h in hits if h.chunk.status != "active"]
            cross_in = [h.chunk.citation for h in hits if h.chunk.tenant_id != item["tenant_id"]]
            ret_exp_leak += len(exp_in)
            ret_cross_leak += len(cross_in)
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
            ret_rows.append({
                **item,
                "rank": rank,
                "outcome": outcome,
                "error_type": None,
                "error_message": None,
                "returned": [f"{h.chunk.contract_id} | {h.chunk.clause_number}" for h in hits],
                "expired_leaks": exp_in,
                "cross_tenant_leaks": cross_in,
            })
        except Exception as exc:
            ret_api_err += 1
            ret_rows.append({
                **item,
                "rank": None,
                "outcome": "api_error",
                "error_type": _classify_error(exc),
                "error_message": _safe_err(exc, secret),
                "returned": [],
                "expired_leaks": [],
                "cross_tenant_leaks": [],
            })

    # 3) Cevap Yok (10 soru)
    print("[3/4] 10 cevap-yok sorusu çalıştırılıyor...", flush=True)
    no_rows: list[dict[str, Any]] = []
    no_correct = no_wrong = no_api_err = 0
    no_exp_leak = no_cross_leak = 0
    for item in q_data["no_answer"]:
        _guard_budget(1)
        time.sleep(QUERY_SLEEP_SECONDS)
        calls_made += 1
        emb_in_tokens += max(1, len(item["query"]) // 4)
        try:
            hits = store.hybrid_search(
                tenant_id=item["tenant_id"],
                query=item["query"],
                supplier_id=item.get("supplier_id"),
                active_only=bool(item.get("active_only", True)),
                top_k=5,
            )
            exp_in = [h.chunk.citation for h in hits if h.chunk.status != "active"]
            cross_in = [h.chunk.citation for h in hits if h.chunk.tenant_id != item["tenant_id"]]
            no_exp_leak += len(exp_in)
            no_cross_leak += len(cross_in)
            if not hits:
                no_correct += 1
                outcome = "correct"
            else:
                no_wrong += 1
                outcome = "wrong"
            no_rows.append({
                **item,
                "outcome": outcome,
                "error_type": None,
                "error_message": None,
                "returned": [f"{h.chunk.contract_id} | {h.chunk.clause_number}" for h in hits],
                "expired_leaks": exp_in,
                "cross_tenant_leaks": cross_in,
            })
        except Exception as exc:
            no_api_err += 1
            no_rows.append({
                **item,
                "outcome": "api_error",
                "error_type": _classify_error(exc),
                "error_message": _safe_err(exc, secret),
                "returned": [],
                "expired_leaks": [],
                "cross_tenant_leaks": [],
            })

    # 4) Çıkarım (16 madde + 7 quantity_below sınırı = 23 LLM çağrısı -> toplam 60 <= 65!)
    print("[4/4] 16 çıkarım maddesi (+7 eşik altı kontrol = 23 çağrı) çalıştırılıyor...", flush=True)
    ext_rows: list[dict[str, Any]] = []
    models_seen: set[str] = set()
    ext_api_err = 0
    raw_correct = raw_wrong = raw_missed = 0
    val_correct = val_wrong = val_missed = 0
    validator_rejected_correct: list[dict[str, Any]] = []
    raw_field_stats = {k: {"correct": 0, "wrong": 0, "missed": 0} for k in ("discount_rate", "quantity_threshold", "payment_days", "validity")}
    val_field_stats = {k: {"correct": 0, "wrong": 0, "missed": 0} for k in ("discount_rate", "quantity_threshold", "payment_days", "validity")}

    for item in q_data["extraction"]:
        chunk = chunk_by_key[(item["contract_id"], item["clause_number"])]

        _guard_budget(1, est_extra_usd=0.002)
        time.sleep(LLM_SLEEP_SECONDS)
        calls_made += 1
        r_main = _invoke_extraction_once(llm, chunk, item["order_quantity"], secret)
        llm_in_tokens += r_main["input_tokens"]
        llm_out_tokens += r_main["output_tokens"]
        if r_main["responding_model"]:
            models_seen.add(r_main["responding_model"])

        r_below: Optional[dict[str, Any]] = None
        if item.get("quantity_below") is not None and r_main["error_type"] is None:
            _guard_budget(1, est_extra_usd=0.002)
            time.sleep(LLM_SLEEP_SECONDS)
            calls_made += 1
            r_below = _invoke_extraction_once(llm, chunk, item["quantity_below"], secret)
            llm_in_tokens += r_below["input_tokens"]
            llm_out_tokens += r_below["output_tokens"]
            if r_below["responding_model"]:
                models_seen.add(r_below["responding_model"])

        if r_main["error_type"] is not None or (r_below is not None and r_below["error_type"] is not None):
            err_src = r_main if r_main["error_type"] else r_below
            ext_api_err += 1
            ext_rows.append({
                **item,
                "error_type": err_src["error_type"],
                "error_message": err_src["error_message"],
                "responding_model": r_main["responding_model"],
                "raw_call": r_main,
                "raw_below_call": r_below,
                "raw_outcome": "api_error",
                "validated_outcome": "api_error",
                "raw_failed_fields": [],
                "validated_failed_fields": [],
                "validator_warnings": [],
                "validator_rejected_correct_fields": [],
            })
            continue

        # 1) Ham Gemini çıktısı
        raw_d = r_main["raw_discount_rate"]
        raw_db = r_below["raw_discount_rate"] if r_below else None
        raw_p = r_main["raw_payment_days"]
        raw_s = chunk.status  # Geçerlilik YAML/tarihten deterministik türetilir

        raw_outcome, raw_checks, raw_failed = _evaluate_extraction_row(item, chunk, raw_d, raw_db, raw_p, raw_s)
        if raw_outcome == "correct":
            raw_correct += 1
        elif raw_outcome == "missed":
            raw_missed += 1
        else:
            raw_wrong += 1
        for fname, ok, missed in raw_checks:
            raw_field_stats[fname]["correct" if ok else ("missed" if missed else "wrong")] += 1

        # 2) Doğrulayıcı sonrası (canlı guardrail)
        val_warnings: list[str] = []
        val_d = raw_d
        if val_d is not None:
            ok_d, why_d = _live_text_supports_discount(chunk.text, chunk.title, val_d, item["order_quantity"])
            if not ok_d:
                val_warnings.append(f"discount_rate={val_d} reddedildi ({why_d})")
                val_d = None
        val_db = raw_db
        if val_db is not None and item.get("quantity_below") is not None:
            ok_db, why_db = _live_text_supports_discount(chunk.text, chunk.title, val_db, item["quantity_below"])
            if not ok_db:
                val_warnings.append(f"below_discount_rate={val_db} reddedildi ({why_db})")
                val_db = None
        val_p = raw_p
        if val_p is not None:
            if not _live_text_supports_payment_days(chunk.text, chunk.title, val_p):
                val_warnings.append(f"payment_days={val_p} reddedildi (metinde desteklenmiyor)")
                val_p = None

        val_outcome, val_checks, val_failed = _evaluate_extraction_row(item, chunk, val_d, val_db, val_p, raw_s)
        if val_outcome == "correct":
            val_correct += 1
        elif val_outcome == "missed":
            val_missed += 1
        else:
            val_wrong += 1
        for fname, ok, missed in val_checks:
            val_field_stats[fname]["correct" if ok else ("missed" if missed else "wrong")] += 1

        # Doğrulayıcının yanlışlıkla reddettiği doğru alanları ayrıca kaydet
        rejected_correct_fields = []
        raw_check_map = {fn: ok for fn, ok, _ in raw_checks}
        val_check_map = {fn: ok for fn, ok, _ in val_checks}
        for fn in raw_check_map:
            if raw_check_map[fn] and not val_check_map[fn]:
                rejected_correct_fields.append(fn)
        if rejected_correct_fields:
            validator_rejected_correct.append({
                "id": item["id"],
                "contract_id": item["contract_id"],
                "clause_number": item["clause_number"],
                "fields": rejected_correct_fields,
                "warnings": val_warnings,
            })

        ext_rows.append({
            **item,
            "error_type": None,
            "error_message": None,
            "responding_model": r_main["responding_model"],
            "raw_discount_rate": raw_d,
            "raw_discount_below": raw_db,
            "raw_payment_days": raw_p,
            "validated_discount_rate": val_d,
            "validated_discount_below": val_db,
            "validated_payment_days": val_p,
            "got_status": raw_s,
            "raw_outcome": raw_outcome,
            "validated_outcome": val_outcome,
            "raw_failed_fields": raw_failed,
            "validated_failed_fields": val_failed,
            "validator_warnings": val_warnings,
            "validator_rejected_correct_fields": rejected_correct_fields,
        })

    sample_embs = store._collection.peek(limit=1).get("embeddings")
    emb_dim = len(sample_embs[0]) if sample_embs is not None and len(sample_embs) > 0 else 0
    total_cost = _estimate_cost(emb_in_tokens, llm_in_tokens, llm_out_tokens)
    result = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "mode": "canlı Gemini",
        "configured_llm_model": cfg.gemini_model,
        "responding_models": sorted(models_seen),
        "embedding_model": cfg.gemini_embedding_model,
        "embedding_dimension": emb_dim,
        "calls_including_two_tests": calls_made,
        "estimated_tokens": {
            "embedding_input": emb_in_tokens,
            "llm_input": llm_in_tokens,
            "llm_output": llm_out_tokens,
        },
        "estimated_cost_usd_paid_tier": round(total_cost, 6),
        "retrieval": {
            "total": len(ret_rows),
            "correct_rank1": ret_rank1,
            "correct_top5": ret_top5,
            "wrong": ret_wrong,
            "missed": ret_missed,
            "api_errors": ret_api_err,
            "expired_safety_errors": ret_exp_leak,
            "cross_tenant_safety_errors": ret_cross_leak,
            "rows": ret_rows,
        },
        "extraction": {
            "total": len(ext_rows),
            "api_errors": ext_api_err,
            "raw": {
                "correct": raw_correct,
                "wrong": raw_wrong,
                "missed": raw_missed,
                "fields": raw_field_stats,
            },
            "validated": {
                "correct": val_correct,
                "wrong": val_wrong,
                "missed": val_missed,
                "fields": val_field_stats,
            },
            "validator_rejected_correct": validator_rejected_correct,
            "rows": ext_rows,
        },
        "no_answer": {
            "total": len(no_rows),
            "correct": no_correct,
            "wrong": no_wrong,
            "api_errors": no_api_err,
            "expired_safety_errors": no_exp_leak,
            "cross_tenant_safety_errors": no_cross_leak,
            "rows": no_rows,
        },
    }

    out_file = Path(raw_out_path)
    out_file.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(result, ensure_ascii=False, indent=2)
    # Son güvenlik bariyeri: dosyada asla API anahtarı bulunamaz
    if secret and len(secret) > 4 and secret in serialized:
        raise RuntimeError("GÜVENLİK İHLALİ: Ham çıktıda anahtar tespit edildi, dosya yazılmadı!")
    out_file.write_text(serialized + "\n", encoding="utf-8")

    print(f"TAMAMLANDI | çağrı={calls_made} (2 test dahil) | tahmini maliyet=${total_cost:.5f} | modeller={sorted(models_seen)}")
    print(f"Erişim (24): Rank1={ret_rank1} Top5={ret_top5} Wrong={ret_wrong} Missed={ret_missed} APIErr={ret_api_err} ExpLeak={ret_exp_leak} CrossLeak={ret_cross_leak}")
    print(f"Çıkarım Ham (16): Correct={raw_correct} Wrong={raw_wrong} Missed={raw_missed} APIErr={ext_api_err}")
    print(f"Çıkarım Doğrulanmış (16): Correct={val_correct} Wrong={val_wrong} Missed={val_missed} GuardrailRejectedCorrect={len(validator_rejected_correct)}")
    print(f"Cevap Yok (10): Correct={no_correct} Wrong={no_wrong} APIErr={no_api_err} ExpLeak={no_exp_leak} CrossLeak={no_cross_leak}")
    return result


if __name__ == "__main__":
    run_gemini_live_benchmark()
