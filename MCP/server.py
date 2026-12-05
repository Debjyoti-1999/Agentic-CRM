from contextlib import asynccontextmanager
from typing import Annotated, AsyncIterator, Literal, Optional
import logging
import sys

from mcp.server.fastmcp import FastMCP
from pydantic import EmailStr, Field

from config import get_settings
from crm_service import CRMService
from store import IdempotencyStore, MYSQL_SCHEMA, MySQLConfig, SimpleMySQLPool
from observability import observed_tool
import hashlib, json

settings = get_settings()

db_pool: Optional[SimpleMySQLPool] = None
crm_service: Optional[CRMService] = None



logging.basicConfig(
    level=getattr(logging, getattr(settings, "log_level", "INFO").upper(), logging.INFO),
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    stream=sys.stderr,
    force=True,  # overrides any handlers set up earlier by imports
)
logger = logging.getLogger(__name__)

# Initialize MCP server with startup/shutdown lifespan
mcp = FastMCP("CRM MCP Server", host="127.0.0.1", port=8000,stateless_http=True)


def init_services() -> None:
    global db_pool, crm_service
    
    mysql_cfg = MySQLConfig(
        host=settings.mysql_host,
        port=settings.mysql_port,
        user=settings.mysql_user,
        password=settings.mysql_password,
        database=settings.mysql_database,
        pool_size=settings.mysql_pool_size,
    )
    
    logger.info("Starting MySQL pool host=%s port=%s db=%s", mysql_cfg.host, mysql_cfg.port, mysql_cfg.database)
    
    pool = SimpleMySQLPool(mysql_cfg)
    pool.ping()
    
    logger.info("MySQL ping succeeded")
    
    with pool.transaction() as cur:
        cur.execute(MYSQL_SCHEMA)
    logger.info("Schema initialization completed")
    
    db_pool = pool
    crm_service = CRMService(
            store=IdempotencyStore(
            pool=pool,
            lease_seconds=getattr(settings, "idempotency_lease_seconds", 60),
        )
    )


def _get_service() -> CRMService:
    if crm_service is None:
        raise RuntimeError("CRMService is not initialized. Ensure server lifespan ran.")
    return crm_service




def make_idempotency_key(name, email, company) -> str:
    payload = json.dumps(
        [name.strip().lower(), email.strip().lower(),
         company.strip().lower()],
        separators=(",", ":"),
    )
    return "lead-" + hashlib.sha256(payload.encode()).hexdigest()[:32]

# NOTE: @mcp.tool() must be the OUTERMOST decorator, @observed_tool the inner one.
# observed_tool converts exceptions (CRMError, ValueError, anything else) into
# structured results, logs one line per call, and adds a correlation_id.


@mcp.tool()
@observed_tool
def search_lead(
    email: Annotated[
        EmailStr,
        Field(description="Email address of the customer to search for"),
    ]
) -> dict:
    """
    Search the CRM for an existing lead using customer email.
    Use this before creating a new lead.
    """
    return _get_service().search_lead(str(email))


@mcp.tool()
@observed_tool
def create_lead(
    name: Annotated[
        str,
        Field(description="Customer's full name"),
    ],
    email: Annotated[
        EmailStr,
        Field(description="Customer's email address"),
    ],
    company: Annotated[
        str,
        Field(description="Customer's company name"),
    ],
    requirement: Annotated[
        str,
        Field(description="Product or service the customer needs"),
    ],
    budget: Annotated[
        int,
        Field(gt=0, description="Customer's budget in USD"),
    ],
) -> dict:
    """
    Create a new customer lead in the CRM.

    Search for an existing lead first.
    Only create a lead after the customer has confirmed the information.

    Only tell the customer the lead was saved if the result has success=true
    and a lead_id. If error_category is UNKNOWN_OUTCOME, do not claim success:
    verify with search_lead.
    """

    idempotency_key=make_idempotency_key(name,email,company)
    
    return _get_service().create_lead(
        name=name,
        email=str(email),
        company=company,
        requirement=requirement,
        budget=budget,
        idempotency_key=idempotency_key,
        tenant_id=settings.default_tenant_id,
    )


@mcp.tool()
@observed_tool
def get_lead(
    lead_id: Annotated[
        str,
        Field(description="Unique CRM lead ID"),
    ]
) -> dict:
    """
    Retrieve complete details of a lead using its CRM ID.
    """
    return _get_service().get_lead(lead_id)


@mcp.tool()
@observed_tool
def update_lead(
    lead_id: Annotated[
        str,
        Field(description="Unique CRM lead ID"),
    ],
    name: str | None = None,
    company: str | None = None,
    requirement: str | None = None,
    budget: int | None = None,
) -> dict:
    """
    Update existing lead information.

    Only provide fields that need to be changed.
    """
    updates = {
        "name": name,
        "company": company,
        "requirement": requirement,
        "budget": budget,
    }

    updates = {
        key: value
        for key, value in updates.items()
        if value is not None
    }

    if not updates:
        return {
            "success": False,
            "error_category": "VALIDATION",
            "error_code": "NO_FIELDS_TO_UPDATE",
            "message": "Provide at least one field to update.",
            "retryable": False,
            "outcome_known": True,
        }

    return _get_service().update_lead(lead_id, updates)


@mcp.tool()
@observed_tool
def update_lead_status(
    lead_id: str,
    status: Literal[
        "NEW",
        "QUALIFIED",
        "CONTACTED",
        "CONVERTED",
        "LOST",
    ],
) -> dict:
    """
    Update the status of an existing CRM lead.
    """
    return _get_service().update_status(lead_id, status)


if __name__ == "__main__":
    init_services()
    try:
        mcp.run(transport="streamable-http")
    finally:
        if db_pool:
            db_pool.close_all()