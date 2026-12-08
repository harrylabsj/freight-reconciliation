def test_pilot_counts_normal_registration_review_and_first_formal_internal_release(golden_case):
    service = golden_case["svc"]
    case_id, run_id = golden_case["case_id"], golden_case["run_id"]
    report = service.pilot.summary()
    assert report["totals"]["selected"] == report["totals"]["imported"] == report["totals"]["reviewable"] == 1
    assert report["first_bill_24h"]["numerator"] == report["first_bill_24h"]["denominator"] == 1
    assert report["preflight"]["incomplete_count"] == 1

    draft = service.freight_prepare_export(case_id, run_id, "internal review", projection="internal")
    service.admin_confirm(draft["confirmation_id"])
    assert service.pilot.summary()["totals"]["internal_exported"] == 0
    assert service.admin_confirm_freeze(case_id, run_id)["frozen"]
    carrier = service.freight_prepare_export(case_id, run_id, "carrier review", projection="carrier")
    service.admin_confirm(carrier["confirmation_id"])
    assert service.pilot.summary()["totals"]["internal_exported"] == 0

    official = service.freight_prepare_export(case_id, run_id, "internal review", projection="internal")
    service.admin_confirm(official["confirmation_id"])
    service.admin_confirm(official["confirmation_id"])
    report = service.pilot.summary()
    assert report["totals"]["internal_exported"] == 1
    assert report["reuse_45d"] == {"numerator": 0, "denominator": 0, "pending": 1, "rate": None}
