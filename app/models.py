from __future__ import annotations

from typing import Any, Dict, List, Optional

from pydantic import BaseModel, Field, field_validator


class SimulationInput(BaseModel):
    """
    User input for product simulation.
    
    Attributes:
        product_name: Name of the product (e.g., "Electric Cooker")
        product_description: Detailed description of product capabilities
        features: List of key features (e.g., ["fast heating", "low power"])
        price: Price in local currency (must be > 0)
        pricing_strategy: Strategy ("penetration", "premium", "value-based")
        target_audience: Audience segment (e.g., "middle-class households")
        market_scenario: Market context (e.g., "Iran-US war causing LPG shortage")
        region: Geographic region (e.g., "India", "US", "EU")
    """
    product_name: str
    product_description: str
    features: List[str]
    price: float
    pricing_strategy: str
    target_audience: str
    market_scenario: str
    region: str

    @field_validator("price")
    @classmethod
    def validate_price(cls, value: float) -> float:
        if value <= 0:
            raise ValueError("Price must be > 0")
        return value


class SimulateRequest(BaseModel):
    """
    API request to run a simulation.
    
    Attributes:
        input: SimulationInput with product & market details
        num_steps: Number of simulation steps (1-120, default 5)
    """
    input: SimulationInput
    num_steps: int = Field(default=5, ge=1, le=120)


class RecommendRequest(BaseModel):
    """
    API request to generate strategic recommendations.
    
    Attributes:
        config: Current simulation configuration
        current_score: Current evaluation score (0-100)
        current_state: Optional snapshot of current simulation state
        market_context: Optional fixed market conditions to use
        num_steps: Steps to simulate per recommendation variant (1-120, default 5)
    """
    config: Dict[str, Any]
    current_score: float
    current_state: Optional[Dict[str, Any]] = None
    market_context: Optional[Dict[str, Any]] = None
    num_steps: int = Field(default=5, ge=1, le=120)


class EngineStatus(BaseModel):
    """Health plus what the engine is actually running with (no secrets)."""
    status: str
    llm_agents: bool = False
    llm_provider: Optional[str] = None
    llm_model: Optional[str] = None
    grok_configured: bool = False


class SimulateResponse(BaseModel):
    """
    Complete simulation results.
    
    Attributes:
        simulation_id: Unique ID for this simulation
        steps_run: Number of steps actually executed
        history: List of state snapshots after each step
        agent_logs: Detailed agent reasoning per step
        market_context: Market analysis results
        evaluation: Success scoring and categorization
        recommendation: Strategic recommendations
        final_state: State snapshot at end of simulation
        warnings: List of error/warning codes
        diagnostics: Detailed execution mode tracking
    """
    simulation_id: str
    steps_run: int
    history: List[Dict[str, Any]]
    agent_logs: List[Dict[str, Any]]
    market_context: Dict[str, Any]
    evaluation: Dict[str, Any]
    recommendation: Dict[str, Any]
    final_state: Dict[str, Any]
    warnings: List[str] = Field(default_factory=list)
    diagnostics: Dict[str, Any] = Field(default_factory=dict)


class PRDParseResponse(BaseModel):
    """
    Parsed product requirements from document.
    
    Extracted from PRD files using OCR/PDF parsing.
    
    Attributes:
        product_name: Extracted product name
        product_description: Extracted description
        features: Extracted feature list
        price: Extracted price (optional)
        pricing_strategy: Inferred pricing strategy
        target_audience: Inferred target segment
        market_scenario: Context or use case
        region: Geographic focus
        extraction_confidence: Confidence score of extraction (0-1)
        warnings: Any issues found during parsing
    """
    product_name: str
    product_description: str
    features: List[str]
    price: Optional[float] = None
    pricing_strategy: str = "competitive"
    target_audience: str = "middle_income"
    market_scenario: str
    region: str = "IN"
    extraction_confidence: float = Field(default=0.8, ge=0.0, le=1.0)
    warnings: List[str] = Field(default_factory=list)
