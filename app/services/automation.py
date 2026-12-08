import logging

from sqlalchemy.exc import SQLAlchemyError

from app.services.github import GitHubProvider, ProviderError
from app.services.leads import save_new_leads
from app.db.session import AsyncSessionLocal as session_factory

logger = logging.getLogger(__name__)


async def auto_sync_github_gigs():
    logger.info("Background sync started")
    provider = GitHubProvider()

    try:
        fetched_leads = await provider.fetch_leads("fastapi")
    except ProviderError as e:
        logger.error("Background sync failed: %s", e)
        return
    except Exception as e:
        logger.error("Background sync failed: %s", type(e).__name__)
        return

    try:
        async with session_factory() as db:
            saved_leads = await save_new_leads(db, fetched_leads)
    except SQLAlchemyError as e:
        logger.error("Background sync could not save leads: %s", type(e).__name__)
        return

    if saved_leads:
        logger.info("Background sync saved %d new leads", len(saved_leads))
    else:
        logger.info("Background sync found no new leads")