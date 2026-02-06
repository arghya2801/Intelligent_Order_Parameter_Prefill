"""
Prefill Router — exposes the prefill service as an API endpoint.
"""

from typing import Optional
from pydantic import BaseModel
from fastapi import APIRouter, Request, HTTPException

from services.prefill_service import compute_prefill

router = APIRouter()


class PrefillRequest(BaseModel):
    client_id: str
    symbol: str
    direction: str = "BUY"
    quantity: Optional[int] = None


class PrefillResponse(BaseModel):
    suggestions: dict
    explanations: dict
    confidence: dict


@router.post("/", response_model=PrefillResponse)
async def get_prefill(req: PrefillRequest, request: Request):
    """
    Given a client, symbol, direction, and optional quantity, return
    intelligent suggestions for all order parameters.
    """
    market_service = request.app.state.market_service

    # Get live market data for the symbol
    md = market_service.get_symbol_data(req.symbol)
    if not md:
        raise HTTPException(status_code=404, detail=f"No market data for {req.symbol}")

    result = compute_prefill(
        client_id=req.client_id,
        symbol=req.symbol,
        direction=req.direction,
        quantity=req.quantity,
        market_data=md,
    )
    return result
