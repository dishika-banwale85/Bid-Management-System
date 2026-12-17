from collections import Counter, defaultdict
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import or_, select
from sqlalchemy.orm import Session, joinedload, selectinload

from app.api.bids import _checklist_rollups
from app.core.security import current_user, require_role
from app.db import get_db
from app.models import (
    AuditLog, Bid, BidStatus, ComplianceRequest, Document, RequestStatus, RequestStep, StepKind,
    StepStatus, User, WorkflowTemplate,
)
from app.services.access_service import active_bid_clause, active_request_bid_clause, bid_visibility_clause, request_visibility_clause
from app.services.workflow_service import DOCUMENT_LABELS, REQUIRED_DOCUMENT_ORDER

router = APIRouter(tags=["dashboard"])
TERMINAL_BID_STATUSES = {"COMPLETED", "CLOSED"}
STATUS_LABELS = {"IN_PROGRESS": "Ongoing", "COMPLETED": "Completed", "CLOSED": "Closed"}
TYPE_LABELS = {
    "TENDER_FEE": "Tender Fee", "EMD_CHALLAN": "EMD by Challan",
    "EMD_BG": "EMD by Bank Guarantee", "FINANCIAL_DOCUMENTS": "Financial Documents",
    "POWER_OF_ATTORNEY": "Power of Attorney", "DECLARATION": "Declaration / Undertaking",
    "HR_DOCUMENTS": "CVs",
    "OMS_PACE_REDFLAG": "OMS / PACE / Red flag",
}


def _date_value(value):
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value)[:10])
    except (TypeError, ValueError):
        return None


def _created_date(value):
    return value.date() if isinstance(value, datetime) else value


def _effective_bid_status(bid, requests):
    status = str(bid.status or "IN_PROGRESS").upper()
    if status in TERMINAL_BID_STATUSES:
        return "COMPLETED"
    submitted_requests = [req for req in requests if req.status != RequestStatus.DRAFT]
    if submitted_requests and all(req.status == RequestStatus.COMPLETED for req in submitted_requests):
        return "COMPLETED"
    return "IN_PROGRESS" if status not in TERMINAL_BID_STATUSES else status


def _tab_bid_match(tab, bid_status):
    if tab == "completed":
        return bid_status == "COMPLETED"
    if tab in {"ongoing", "not_completed"}:
        return bid_status != "COMPLETED"
    return True


def _tab_request_match(tab, request):
    if tab == "completed":
        return request.status == RequestStatus.COMPLETED
    if tab == "ongoing":
        return request.status != RequestStatus.COMPLETED and str(request.bid.status).upper() not in TERMINAL_BID_STATUSES
    if tab == "not_completed":
        return request.status != RequestStatus.COMPLETED
    return True


def _period_count(records, start, end, date_getter):
    return sum(1 for row in records if (d := date_getter(row)) is not None and start <= d <= end)


def _kpi(value, previous, sparkline):
    return {"value": value, "previous_period_value": previous, "sparkline": sparkline[-12:]}


@router.get("/dashboard")
def dashboard(
    status: str | None = None,
    request_type: str | None = None,
    bid_id: int | None = None,
    date_from: date | None = None,
    date_to: date | None = None,
    client: str | None = None,
    tab: str = "all",
    search: str | None = None,
    page: int = 1,
    page_size: int = 20,
    db: Session = Depends(get_db),
    user: User = Depends(current_user),
):
    page = max(1, page)
    page_size = min(100, max(1, page_size))
    tab = tab.lower() if tab.lower() in {"ongoing", "completed", "not_completed", "all"} else "all"
    client = (client or "").strip()
    search = (search or "").strip()
    today = datetime.now(ZoneInfo("Asia/Kolkata")).date()
    end = date_to or today
    start = date_from or (end - timedelta(days=29))
    if start > end:
        start, end = end, start
    span = (end - start) + timedelta(days=1)
    previous_start, previous_end = start - span, start - timedelta(days=1)
    visible_requests = request_visibility_clause(user)

    # Two bulk reads replace the former relationship access inside per-bid loops.
    all_requests = db.scalars(
        select(ComplianceRequest)
        .options(joinedload(ComplianceRequest.bid))
        .join(Bid)
        .where(visible_requests, active_bid_clause())
    ).unique().all()
    all_bids = db.scalars(
        select(Bid).where(bid_visibility_clause(user),Bid.is_draft.is_(False)).order_by(Bid.submission_deadline)
    ).all()
    draft_bids = db.scalars(select(Bid).where(bid_visibility_clause(user),Bid.is_draft.is_(True))).all()
    requests_by_bid = defaultdict(list)
    for request in all_requests:
        if request.bid:
            requests_by_bid[request.bid_id].append(request)
    requests_by_bid = dict(requests_by_bid)

    client_filter = client.casefold()
    search_filter = search.casefold()
    matching_type_bids = {
        req.bid_id for req in all_requests
        if req.status!=RequestStatus.DRAFT and (not request_type or req.type == request_type)
    }

    def bid_matches(bid, window_start=None, window_end=None):
        if bid_id and bid.id != bid_id:
            return False
        if client_filter and client_filter not in (bid.client_name or "").casefold():
            return False
        if search_filter and search_filter not in " ".join((bid.client_name or "", bid.rfp_reference or "", bid.project_title or "")).casefold():
            return False
        if request_type and bid.id not in matching_type_bids:
            return False
        if window_start and window_end:
            created = _created_date(bid.created_at)
            if created is None or not window_start <= created <= window_end:
                return False
        effective = _effective_bid_status(bid, requests_by_bid.get(bid.id, []))
        return _tab_bid_match(tab, effective)

    def request_matches(request, window_start=None, window_end=None, apply_legacy_status=False):
        bid = request.bid
        if bid is None or (bid_id and request.bid_id != bid_id):
            return False
        if request.status == RequestStatus.DRAFT:
            return False
        if request_type and request.type != request_type:
            return False
        if client_filter and client_filter not in (bid.client_name or "").casefold():
            return False
        if search_filter and search_filter not in " ".join((bid.client_name or "", bid.rfp_reference or "", bid.project_title or "")).casefold():
            return False
        if window_start and window_end:
            created = _created_date(request.created_at)
            if created is None or not window_start <= created <= window_end:
                return False
        if not _tab_request_match(tab, request):
            return False
        if apply_legacy_status and status and request.status.value != status:
            return False
        return True

    selected_bids = [b for b in all_bids if bid_matches(b, start, end)]
    previous_bids = [b for b in all_bids if bid_matches(b, previous_start, previous_end)]
    selected_requests = [r for r in all_requests if request_matches(r, start, end)]
    previous_requests = [r for r in all_requests if request_matches(r, previous_start, previous_end)]
    table_requests = [r for r in selected_requests if not status or r.status.value == status]
    request_ids = {r.id for r in selected_requests}
    previous_request_ids = {r.id for r in previous_requests}
    selected_bid_ids = [b.id for b in selected_bids]
    previous_bid_ids = {b.id for b in previous_bids}

    # One workflow query serves all roles. Only the relevant workflow step kind counts.
    # active_rows = []
    # if user.role.name in {"APPROVER", "PACE_COORDINATOR"}:
    #     desired_kind = StepKind.APPROVAL if user.role.name == "APPROVER" else StepKind.ACTION
    #     active_rows = db.execute(
    #         select(RequestStep.request_id, ComplianceRequest.created_by)
    #         .join(ComplianceRequest, ComplianceRequest.id == RequestStep.request_id)
    #         .join(RequestStep.workflow_step)
    #         .where(
    #             RequestStep.status == StepStatus.ACTIVE,
    #             ComplianceRequest.status == RequestStatus.IN_APPROVAL,
    #             ComplianceRequest.created_by != user.id,
    #             RequestStep.workflow_step.has(assigned_role=user.role.name, step_kind=desired_kind),
    #         )
    #     ).all()
    # pending_request_ids = {request_id for request_id, _ in active_rows}
    # approvals = len(request_ids & pending_request_ids)
    # previous_approvals = len(previous_request_ids & pending_request_ids)

    def overdue_sets(requests, bids):
        bid_overdue=[b for b in bids if b.submission_deadline<today and (b.bid_status.value if hasattr(b.bid_status,"value") else str(b.bid_status))!=BidStatus.SUBMITTED.value]
        overdue_requests=[]
        for req in requests:
            if req.status in (RequestStatus.DRAFT,RequestStatus.COMPLETED):continue
            form=req.form_data or {};due_values=[]
            for field,label in (("last_emd_submission_date","EMD submission"),("expected_refund_date","Expected refund")):
                due=_date_value(form.get(field))
                if due and due<today and (field!="expected_refund_date" or not req.refund_received_at):due_values.append((due,label))
            if due_values:
                due,label=min(due_values,key=lambda item:item[0]);overdue_requests.append((req,due,label))
        return bid_overdue,overdue_requests


    overdue_bids, overdue_refunds = overdue_sets(selected_requests, selected_bids)
    previous_overdue_bids, previous_overdue_refunds = overdue_sets(previous_requests, previous_bids)
    overdue_value = len(overdue_bids) + len(overdue_refunds)
    previous_overdue_value = len(previous_overdue_bids) + len(previous_overdue_refunds)
    overdue_items=[{"kind":"bid","bid_id":b.id,"client_name":b.client_name,"rfp_reference":b.rfp_reference,"date":b.submission_deadline.isoformat(),"label":"Bid submission"} for b in overdue_bids]
    overdue_items.extend({"kind":"request","request_id":r.id,"bid_id":r.bid_id,"client_name":r.bid.client_name if r.bid else "","rfp_reference":r.bid.rfp_reference if r.bid else "","date":due.isoformat(),"label":label} for r,due,label in overdue_refunds)

    # The checklist helper performs one aggregate query for every visible bid.
    rollups = _checklist_rollups(db, selected_bid_ids, exclude_drafts=True)
    counts_by_status = Counter(
    b.bid_status.value if hasattr(b.bid_status, "value") else str(b.bid_status)
    for b in selected_bids
    )
    requests_by_type = Counter(r.type for r in selected_requests)
    request_counts_by_bid=Counter(r.bid_id for r in selected_requests)
    requests_by_bid_data=[{"bid_id":bid.id,"client_name":bid.client_name,"rfp_reference":bid.rfp_reference,"count":request_counts_by_bid[bid.id]} for bid in all_bids if request_counts_by_bid.get(bid.id)]
    def draft_bid_matches(bid, window_start, window_end):
        created=_created_date(bid.created_at)
        if window_start and window_end and (created is None or not window_start<=created<=window_end):return False
        if client_filter and client_filter not in (bid.client_name or "").casefold():return False
        if request_type and bid.id not in matching_type_bids:return False
        return not search_filter or search_filter in " ".join((bid.client_name or "",bid.rfp_reference or "",bid.project_title or "")).casefold()
    selected_draft_bids=[b for b in draft_bids if draft_bid_matches(b,start,end)]
    previous_draft_bids=[b for b in draft_bids if draft_bid_matches(b,previous_start,previous_end)]
    def draft_request_matches(req, window_start, window_end):
        if req.status!=RequestStatus.DRAFT or req.bid is None or not _tab_request_match(tab,req):return False
        if request_type and req.type!=request_type:return False
        if client_filter and client_filter not in (req.bid.client_name or "").casefold():return False
        if search_filter and search_filter not in " ".join((req.bid.client_name or "",req.bid.rfp_reference or "",req.bid.project_title or "")).casefold():return False
        created=_created_date(req.created_at)
        return not (window_start and window_end and (created is None or not window_start<=created<=window_end))
    selected_draft_requests=[r for r in all_requests if draft_request_matches(r,start,end)]
    previous_draft_requests=[r for r in all_requests if draft_request_matches(r,previous_start,previous_end)]

    completion_ranges = [("0-25%", 0, 25), ("26-50%", 26, 50), ("51-75%", 51, 75), ("76-100%", 76, 100)]
    completion_buckets = []
    for label, lower, upper in completion_ranges:
        completion_buckets.append({
            "bucket": label,
            "count": sum(1 for bid in selected_bids if lower <= rollups.get(bid.id, {}).get("checklist_percent", 0) <= upper),
        })

    now_month = today.replace(day=1)
    month_starts = []
    for offset in range(-8, 4):
        month_number = now_month.month - 1 + offset
        year = now_month.year + month_number // 12
        month = month_number % 12 + 1
        month_starts.append(date(year, month, 1))
    submissions_by_month = []
    for month in month_starts:
        next_month = date(month.year + (month.month == 12), 1 if month.month == 12 else month.month + 1, 1)
        submission_count = sum(1 for bid in selected_bids if month <= bid.submission_deadline < next_month)
        is_future = month > now_month
        submissions_by_month.append({
            "month": month.strftime("%b %Y"),
            "month_key": month.strftime("%Y-%m"),
            "actual": None if is_future else submission_count,
            "forecast": submission_count if is_future or month == now_month else None,
        })

    upcoming_deadlines = []
    for bid in selected_bids:
        deadline = bid.submission_deadline
        if deadline <= today + timedelta(days=365):
            days = (deadline - today).days
            upcoming_deadlines.append({"bid_id": bid.id, "client_name": bid.client_name, "date": deadline.isoformat(), "label": "Submission deadline", "days_until": days, "severity": "red" if days < 0 else "amber" if days <= 3 else "green"})
    for req in selected_requests:
        form = req.form_data or {}
        for field, label in (("last_emd_submission_date", "EMD submission"), ("expected_refund_date", "Expected refund")):
            due = _date_value(form.get(field))
            if due and due <= today + timedelta(days=365) and (field != "expected_refund_date" or not req.refund_received_at):
                days = (due - today).days
                upcoming_deadlines.append({"bid_id": req.bid_id, "request_id": req.id, "client_name": req.bid.client_name if req.bid else "", "date": due.isoformat(), "label": label, "days_until": days, "severity": "red" if days < 0 else "amber" if days <= 3 else "green"})
    upcoming_deadlines.sort(key=lambda item: (item["date"], item.get("request_id", 0)))
    upcoming_deadlines = upcoming_deadlines[:10]

    needs_attention = []
    for bid in selected_bids:
        rollup = rollups.get(bid.id, {})
        missing = rollup.get("missing_count", 0)
        days = (bid.submission_deadline - today).days
        if days < 0 and (bid.bid_status.value if hasattr(bid.bid_status,"value") else str(bid.bid_status)) != BidStatus.SUBMITTED.value:
            issue, priority = f"Submission overdue by {abs(days)} days", 0
        elif days <= 7:
            issue, priority = f"Submission in {days} days", 1
        elif missing:
            issue, priority = f"{missing} documents missing", 2
        else:
            continue
        needs_attention.append({"bid_id": bid.id, "client_name": bid.client_name, "rfp_reference": bid.rfp_reference, "issue": issue, "priority": priority, "date": bid.submission_deadline.isoformat()})
    for req, due, label in overdue_refunds:
        needs_attention.append({"bid_id": req.bid_id, "request_id": req.id, "client_name": req.bid.client_name if req.bid else "", "rfp_reference": req.bid.rfp_reference if req.bid else "", "issue": f"{label} overdue by {(today-due).days} days", "priority": 0, "date": due.isoformat()})
    needs_attention.sort(key=lambda item: (item["priority"], item["date"]))
    needs_attention = needs_attention[:8]

    def weekly_sparkline(rows, date_getter):
        result = []
        for weeks_ago in range(11, -1, -1):
            week_end = today - timedelta(days=weeks_ago * 7)
            week_start = week_end - timedelta(days=6)
            result.append(_period_count(rows, week_start, week_end, date_getter))
        return result

    current_spark_bids = [b for b in all_bids if bid_matches(b)]
    current_spark_requests = [r for r in all_requests if request_matches(r)]
    bids_spark = weekly_sparkline(current_spark_bids, lambda row: _created_date(row.created_at))
    requests_spark = weekly_sparkline(current_spark_requests, lambda row: _created_date(row.created_at))
    overdue_spark = [overdue_value for _ in range(12)]
    kpis = {
        "bids": _kpi(len(selected_bids), len(previous_bids), bids_spark),
        "requests": _kpi(len(selected_requests), len(previous_requests), requests_spark),
        "overdue": _kpi(overdue_value, previous_overdue_value, overdue_spark),
        "drafts": _kpi(len(selected_draft_bids)+len(selected_draft_requests),len(previous_draft_bids)+len(previous_draft_requests),[len(selected_draft_bids)+len(selected_draft_requests)]*12),
    }

    # Keep the original endpoint fields for existing dashboard consumers.
    statuses = {state.value: sum(req.status == state for req in selected_requests) for state in RequestStatus}
    page_total = len(table_requests)
    paged_requests = sorted(table_requests, key=lambda req: req.created_at, reverse=True)[(page-1)*page_size:page*page_size]
    recent_ids = {req.id for req in selected_requests}
    audit_query = select(AuditLog).where(
        or_(AuditLog.request_id.in_(recent_ids), AuditLog.request_id.is_(None))
        if user.role.name == "ADMIN" and recent_ids
        else AuditLog.request_id.in_(recent_ids) if recent_ids
        else AuditLog.request_id.is_(None) if user.role.name == "ADMIN"
        else AuditLog.id == -1
    )
    activity = db.scalars(audit_query.order_by(AuditLog.created_at.desc()).limit(10)).all()
    templates = db.scalars(select(WorkflowTemplate).where(WorkflowTemplate.is_active.is_(True))).all()
    required_types = {template.request_type for template in templates}
    legacy_checklist = []
    for bid in selected_bids:
        done = {req.type for req in requests_by_bid.get(bid.id, []) if req.status == RequestStatus.COMPLETED}
        legacy_checklist.append({"id": bid.id, "client_name": bid.client_name, "department": bid.department, "rfp_reference": bid.rfp_reference, "submission_deadline": bid.submission_deadline.isoformat(), "required_items": len(required_types), "completed_items": len(done & required_types), "progress": round(100 * len(done & required_types) / len(required_types)) if required_types else 0})
    refund_items = [{"request_id": req.id, "bid_id": req.bid_id, "client_name": req.bid.client_name if req.bid else "", "date": due.isoformat(), "amount": (req.form_data or {}).get("amount"), "days_overdue": (today-due).days,"label":label} for req, due, label in overdue_refunds]
    status_names = {"IN_PROGRESS": "Ongoing", "COMPLETED": "Completed"}
    bids_by_status = [{"status": key, "label": status_names.get(key, key.replace("_", " ").title()), "count": value} for key, value in sorted(counts_by_status.items())]
    requests_by_type_data = [{"request_type": key, "label": TYPE_LABELS.get(key, key.replace("_", " ").title()), "count": value} for key, value in sorted(requests_by_type.items())]
    requests_by_bid_data=sorted(requests_by_bid_data,key=lambda row:(-row["count"],row["client_name"].casefold()))
    client_options = sorted({bid.client_name for bid in all_bids if bid.client_name})

    return {
        "counts": {"total_bids": len(selected_bids), "total_requests": len(selected_requests), "draft_bids":len(selected_draft_bids), "draft_requests":len(selected_draft_requests), "requests_by_status": statuses, "overdue_refunds": len(overdue_refunds), "deadlines_next_7_days": sum(1 for row in upcoming_deadlines if 0 <= row["days_until"] <= 7)},
        "bids": len(selected_bids), "requests": len(selected_requests),
        "upcoming_deadlines": len(upcoming_deadlines), "recent_bids": [{**row, "request_count": sum(req.bid_id == row["id"] for req in selected_requests)} for row in legacy_checklist[:6]],
        "checklist": legacy_checklist,
        "upcoming_deadline_items": upcoming_deadlines,
        "overdue_refund_items": refund_items,
        "recent_activity": [{"id": a.id, "action": a.action, "request_id": a.request_id, "user_id": a.user_id, "created_at": a.created_at.isoformat(), "detail": a.detail} for a in activity],
        "requests": [{"id": req.id, "bid_id": req.bid_id, "client_name": req.bid.client_name if req.bid else "", "type": req.type, "status": req.status.value, "created_at": req.created_at.isoformat()} for req in paged_requests],
        "pagination": {"page": page, "page_size": page_size, "total": page_total, "pages": (page_total+page_size-1)//page_size},
        "filters": {"date_from": start.isoformat(), "date_to": end.isoformat(), "client": client, "request_type": request_type, "tab": tab, "clients": client_options},
        "kpis": kpis,
        "bids_by_status": bids_by_status,
        "requests_by_type": requests_by_type_data,
        "requests_by_bid": requests_by_bid_data,
        "draft_counts":{"bids":len(selected_draft_bids),"requests":len(selected_draft_requests)},
        "overdue_items":overdue_items,
        "completion_buckets": completion_buckets,
        "submissions_by_month": submissions_by_month,
        "upcoming_deadlines": upcoming_deadlines,
        "needs_attention": needs_attention,
    }


def _dashboard_status(value):
    return value.value if hasattr(value, "value") else str(value or "")


def _dashboard_iso(value):
    return value.isoformat() if value is not None else None


def _dashboard_request_data(req, include_form=False):
    form = req.form_data or {}
    documents = sorted(req.documents, key=lambda doc: (doc.category, doc.version))
    attached_categories = {doc.category for doc in documents}
    required = list(dict.fromkeys(REQUIRED_DOCUMENT_ORDER.get(req.type, [])))
    missing = [key for key in required if key not in attached_categories]
    data = {
        "id": req.id,
        "bid_id": req.bid_id,
        "type": req.type,
        "status": _dashboard_status(req.status),
        "mail_sent": form.get("mail_sent"),
        "mail_sent_to": form.get("mail_sent_to"),
        "mail_sent_on": form.get("mail_sent_on"),
        "mail_received": form.get("mail_received"),
        "mail_received_from": form.get("mail_received_from"),
        "mail_received_on": form.get("mail_received_on"),
        "documents_attached": len(documents),
        "documents_missing": len(missing),
        "updated_by_name": req.updated_by_name or req.created_by_name,
        "updated_at": _dashboard_iso(req.updated_at or req.created_at),
    }
    if include_form:
        data.update({
            "created_by": req.created_by,
            "created_by_name": req.created_by_name,
            "created_at": _dashboard_iso(req.created_at),
            "form_data": dict(form),
            "documents": [{
                "id": doc.id,
                "category": doc.category,
                "document_type": doc.document_type,
                "filename": doc.filename,
                "version": doc.version,
                "uploaded_by": doc.uploaded_by,
                "created_at": _dashboard_iso(doc.created_at),
            } for doc in documents],
            "missing_documents": [{
                "key": key,
                "label": DOCUMENT_LABELS.get(key, key.replace("_", " ").title()),
            } for key in missing],
        })
    return data


@router.get("/dashboard/bids/{bid_id}")
def dashboard_bid_detail(
    bid_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(current_user),
):
    bid = db.scalar(
        select(Bid)
        .options(selectinload(Bid.requests).selectinload(ComplianceRequest.documents))
        .where(Bid.id == bid_id, bid_visibility_clause(user))
    )
    if bid is None:
        raise HTTPException(status_code=404, detail="Bid not found")
    requests = sorted(bid.requests, key=lambda req: (req.created_at, req.id))
    items = []
    for req in requests:
        row = _dashboard_request_data(req)
        row["bid_name"] = bid.client_name
        items.append(row)
    by_status = Counter(row["status"] for row in items)
    by_type = Counter(row["type"] for row in items)
    return {
        "id": bid.id,
        "project_title": bid.project_title,
        "rfp_number": bid.rfp_reference,
        "client": bid.client_name,
        "status": bid.status,
        "bid_status": _dashboard_status(bid.bid_status),
        "rfp_published_date": _dashboard_iso(bid.rfp_published_date),
        "prebid_query_deadline": _dashboard_iso(bid.prebid_query_deadline),
        "prebid_meeting_date": _dashboard_iso(bid.prebid_meeting_date),
        "submission_deadline": _dashboard_iso(bid.submission_deadline),
        "tender_opening_date": _dashboard_iso(bid.tender_opening_date),
        "compliance_requests": items,
        "counts_by_status": dict(by_status),
        "counts_by_type": dict(by_type),
    }


@router.get("/dashboard/requests/{request_id}")
def dashboard_request_detail(
    request_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(current_user),
):
    req = db.scalar(
        select(ComplianceRequest)
        .options(
            selectinload(ComplianceRequest.bid),
            selectinload(ComplianceRequest.documents),
        )
        .where(
            ComplianceRequest.id == request_id,
            request_visibility_clause(user),
            active_request_bid_clause(),
        )
    )
    if req is None:
        raise HTTPException(status_code=404, detail="Request not found")
    data = _dashboard_request_data(req, include_form=True)
    data.update({"request_id": req.id, "bid_name": req.bid.client_name if req.bid else ""})
    form = req.form_data or {}
    if req.type == "HR_DOCUMENTS":
        data["cvs"] = form.get("cvs") if isinstance(form.get("cvs"), list) else []
    if req.type == "OMS_PACE_REDFLAG":
        for key in (
            "oms_created", "oms_id", "pace_created", "pace_id", "approval_status",
            "red_flag_status", "prebid_mail_reshared", "prebid_mail_to", "red_flag_mail_to",
        ):
            data[key] = form.get(key)
    return data


@router.get("/dashboard/cvs")
def dashboard_cvs(
    added_by: str | None = None,
    designation: str | None = None,
    bid_id: int | None = None,
    date_from: date | None = None,
    date_to: date | None = None,
    db: Session = Depends(get_db),
    user: User = Depends(current_user),
):
    rows = db.execute(
        select(ComplianceRequest, Bid.client_name)
        .join(Bid, Bid.id == ComplianceRequest.bid_id)
        .where(
            ComplianceRequest.type == "HR_DOCUMENTS",
            ComplianceRequest.status != RequestStatus.DRAFT,
            request_visibility_clause(user),
            active_request_bid_clause(),
            *([ComplianceRequest.bid_id == bid_id] if bid_id is not None else []),
        )
        .order_by(ComplianceRequest.id)
    ).all()
    items = []
    candidate_rows = []
    for req, bid_name in rows:
        form = req.form_data or {}
        cvs = form.get("cvs") or []
        if not isinstance(cvs, list):
            continue
        for cv in cvs:
            if not isinstance(cv, dict):
                continue
            selected = cv.get("other") or cv.get("designation") or ""
            cv_designation = (cv.get("other_custom") or "Other") if selected == "Other" else selected
            created = _date_value(cv.get("date_created"))
            if added_by and added_by.casefold() not in str(cv.get("added_by") or "").casefold():
                continue
            if designation and designation.casefold() != str(cv_designation).casefold():
                continue
            if date_from and (created is None or created < date_from):
                continue
            if date_to and (created is None or created > date_to):
                continue
            candidate_rows.append((req, cv, bid_name, cv_designation))
    cv_file_ids = {
        cv.get("cv_file_id")
        for _, cv, _, _ in candidate_rows
        if isinstance(cv.get("cv_file_id"), int)
    }
    documents = {
        doc.id: doc
        for doc in db.scalars(
            select(Document).where(
                Document.id.in_(cv_file_ids),
                Document.request_id.in_({req.id for req, _, _, _ in candidate_rows}),
                Document.category == "hr_certificate",
            )
        ).all()
    }
    for req, cv, bid_name, cv_designation in candidate_rows:
        doc = documents.get(cv.get("cv_file_id"))
        items.append({
                "request_id": req.id,
                "bid_id": req.bid_id,
                "bid_name": bid_name,
                "designation": cv_designation,
                "name": cv.get("name"),
                "date_created": cv.get("date_created"),
                "description": cv.get("description"),
                "added_by": cv.get("added_by"),
                "added_at": cv.get("added_at"),
                "cv_file_name": doc.filename if doc else None,
                "cv_download_url": f"/requests/{req.id}/documents/{doc.id}/download" if doc else None,
            })
    return items


@router.get("/dashboard/oms")
def dashboard_oms(
    oms_created: str | None = None,
    pace_created: str | None = None,
    approval_status: str | None = None,
    red_flag_status: str | None = None,
    bid_id: int | None = None,
    db: Session = Depends(get_db),
    user: User = Depends(current_user),
):
    rows = db.execute(
        select(ComplianceRequest, Bid.client_name)
        .join(Bid, Bid.id == ComplianceRequest.bid_id)
        .where(
            ComplianceRequest.type == "OMS_PACE_REDFLAG",
            ComplianceRequest.status != RequestStatus.DRAFT,
            request_visibility_clause(user),
            active_request_bid_clause(),
            *([ComplianceRequest.bid_id == bid_id] if bid_id is not None else []),
        )
        .order_by(ComplianceRequest.id)
    ).all()
    keys = (
        "oms_created", "oms_id", "pace_created", "pace_id", "approval_status",
        "red_flag_status",
    )
    items = []
    filters = {
        "oms_created": oms_created, "pace_created": pace_created,
        "approval_status": approval_status, "red_flag_status": red_flag_status,
    }
    for req, bid_name in rows:
        form = req.form_data or {}
        if any(value is not None and str(form.get(key) or "").casefold() != value.casefold() for key, value in filters.items()):
            continue
        items.append({
            "request_id": req.id,
            "bid_id": req.bid_id,
            "bid_name": bid_name,
            "status": _dashboard_status(req.status),
            **{key: form.get(key) for key in keys},
            "red_flag_mail_to": form.get("red_flag_mail_to"),
            "prebid_mail_reshared": form.get("prebid_mail_reshared"),
            "prebid_mail_to": form.get("prebid_mail_to"),
            "updated_by_name": req.updated_by_name or req.created_by_name,
            "updated_at": req.updated_at.isoformat() if req.updated_at else None,
        })
    return items


def _tracking_mail_yes(value):
    return value is True or str(value or "").strip().casefold() == "yes"


def _tracking_raw_date(value):
    return value.isoformat() if isinstance(value, (date, datetime)) else value


@router.get("/dashboard/mail-tracking")
def dashboard_mail_tracking(
    date_from: date | None = None,
    date_to: date | None = None,
    sent_to: str | None = None,
    received_from: str | None = None,
    bid_id: int | None = None,
    request_type: str | None = None,
    mail: Literal["sent", "not_sent", "any"] = "any",
    db: Session = Depends(get_db),
    user: User = Depends(current_user),
):
    rows = db.execute(
        select(ComplianceRequest, Bid.client_name)
        .join(Bid, Bid.id == ComplianceRequest.bid_id)
        .where(
            ComplianceRequest.status != RequestStatus.DRAFT,
            request_visibility_clause(user),
            active_request_bid_clause(),
        )
    ).all()
    sent_filter = (sent_to or "").strip().casefold()
    received_filter = (received_from or "").strip().casefold()
    items = []
    sort_dates = {}
    sent_names = {}
    for req, bid_name in rows:
        if bid_id is not None and req.bid_id != bid_id:
            continue
        if request_type and req.type != request_type:
            continue
        form = req.form_data or {}
        sent_on = form.get("mail_sent_on")
        sent_date = _date_value(sent_on)
        if date_from and (sent_date is None or sent_date < date_from):
            continue
        if date_to and (sent_date is None or sent_date > date_to):
            continue
        recipient = form.get("mail_sent_to")
        sender = form.get("mail_received_from")
        if sent_filter and sent_filter not in str(recipient or "").casefold():
            continue
        if received_filter and received_filter not in str(sender or "").casefold():
            continue
        sent = _tracking_mail_yes(form.get("mail_sent"))
        if mail == "sent" and not sent:
            continue
        if mail == "not_sent" and sent:
            continue
        items.append({
            "bid_id": req.bid_id,
            "bid_name": bid_name,
            "request_id": req.id,
            "request_type": req.type,
            "status": _dashboard_status(req.status),
            "mail_sent": form.get("mail_sent"),
            "mail_sent_on": _tracking_raw_date(sent_on),
            "mail_sent_to": recipient,
            "mail_received": form.get("mail_received"),
            "mail_received_on": _tracking_raw_date(form.get("mail_received_on")),
            "mail_received_from": sender,
        })
        sort_dates[req.id] = sent_date or date.min
        name = str(recipient or "").strip()
        if name:
            key = name.casefold()
            if key not in sent_names:
                sent_names[key] = {"name": name, "count": 0}
            sent_names[key]["count"] += 1
    items.sort(key=lambda item: (sort_dates[item["request_id"]], item["request_id"]), reverse=True)
    sent_to_counts = sorted(sent_names.values(), key=lambda item: (-item["count"], item["name"].casefold()))
    return {
        "items": items,
        "summary": {
            "total": len(items),
            "sent_count": sum(1 for item in items if _tracking_mail_yes(item["mail_sent"])),
            "received_count": sum(1 for item in items if _tracking_mail_yes(item["mail_received"])),
            "sent_to": sent_to_counts,
        },
    }
@router.get("/audit")
def audit(db: Session = Depends(get_db), user: User = Depends(require_role("ADMIN")), page: int = 1, page_size: int = 50):
    page = max(1, page)
    page_size = min(100, max(1, page_size))
    rows = db.scalars(select(AuditLog).order_by(AuditLog.created_at.desc()).offset((page-1)*page_size).limit(page_size)).all()
    return [{"id": a.id, "user_id": a.user_id, "action": a.action, "request_id": a.request_id, "old_status": a.old_status, "new_status": a.new_status, "detail": a.detail, "created_at": a.created_at.isoformat()} for a in rows]
