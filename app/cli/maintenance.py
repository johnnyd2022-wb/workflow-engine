"""Maintenance CLI commands intended to run on a schedule (cron / systemd timer)."""

import click

from app.core.db import db_session
from app.core.security.tenant_scope import unscoped


@click.command(name="warm-system-findings")
def warm_system_findings() -> None:
    """Recompute nightly system findings for active orgs.

    The `expired_materials` check rolls over at Pacific/Auckland midnight; the first
    /core load after that pays the ~1s DAG traversal. Run this just after NZ midnight so
    a real user never does. This also audits stock arithmetic and unmatched sales
    for every active live tenant; a quiet tenant must not lose its nightly check.

    Cron (server local time = Pacific/Auckland):
        5 0 * * *  cd /app && uv run workflow warm-system-findings >> /var/log/warm.log 2>&1
    """
    from sqlalchemy.orm import configure_mappers

    # No create_app() here, so import the model modules whose mappers the checks touch
    # (models/__init__.py doesn't pull these two in; the web app gets them via backend.py).
    from app.core.db.models import inventory_movement as _im  # noqa: F401
    from app.core.db.models import inventory_wastage as _iw  # noqa: F401
    from app.core.db.models.organisation import Organisation, OrganisationStatus
    from app.features.compliance_checks.system_findings_cache import prewarm

    configure_mappers()
    db = db_session()
    warmed = failed = skipped = 0
    try:
        with unscoped():
            org_ids = [
                row[0]
                for row in db.query(Organisation.id).filter(Organisation.status == OrganisationStatus.ACTIVE).all()
            ]
            click.echo(f"warming system-findings cache for {len(org_ids)} active org(s)...")
            for org_id in org_ids:
                try:
                    result = prewarm(org_id, db)
                    if result is True:
                        warmed += 1
                    elif result is False:
                        failed += 1
                    else:
                        skipped += 1
                except Exception as exc:  # noqa: BLE001 -- one bad org must not stop the batch
                    db.rollback()
                    failed += 1
                    click.echo(f"  ! {org_id}: {exc}", err=True)
        click.echo(f"warmed {warmed}, failed {failed}, already running {skipped}")
        if failed:
            raise click.ClickException(f"Nightly system checks failed for {failed} organisation(s)")
    finally:
        db.close()


@click.command(name="erase-closed-accounts")
def erase_closed_accounts() -> None:
    """Erase every closed account whose grace period has ended (ACCOUNT-CLOSE).

    Each organisation is erased in its own transaction, all or nothing; one that fails stays closing
    and is retried on the next run.

    The background worker already does this once a day. Both do nothing until [account_closure]
    erase_enabled is on in this environment's ini file.
    """
    from sqlalchemy.orm import configure_mappers

    import app.core.db.models  # noqa: F401 -- every mapper, as the web app has them
    from app.features.account_closure.service import erase_due, erase_enabled

    configure_mappers()
    if not erase_enabled():
        raise click.ClickException("Erasing is switched off: [account_closure] erase_enabled. Nothing was deleted.")
    db = db_session()
    try:
        erased, failed = erase_due(db)
        click.echo(f"erased {erased} closed account(s), failed {failed}")
        if failed:
            raise click.ClickException(f"{failed} account erasure or upload cleanup job(s) failed and will retry")
    finally:
        db.close()


@click.command(name="issue-customer-invoices")
def issue_customer_invoices() -> None:
    """Make the invoices biz-e's customers are due today (BILLING-INVOICES).

    The background worker already does this every hour. Safe to run again: a period is only invoiced once.
    """
    from sqlalchemy.orm import configure_mappers

    import app.core.db.models  # noqa: F401 -- every mapper, as the web app has them
    from app.features.billing.issue import issue_due
    from app.features.billing.service import issuer_org_id

    configure_mappers()
    if issuer_org_id() is None:
        raise click.ClickException("Set [billing] issuer_org_id to biz-e's own organisation first.")
    db = db_session()
    try:
        result = issue_due(db)
        click.echo(f"issued {len(result.issued)} invoice(s), failed for {len(result.failed)} organisation(s)")
        if result.failed:
            raise click.ClickException("Some invoices were not made; see billing_invoice_failed in the log")
    finally:
        db.close()
