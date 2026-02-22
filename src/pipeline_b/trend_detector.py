"""
Trend Detection Module for Rising/Falling Limb Analysis

Identifies whether streamflow at each site is on a rising limb (increasing),
falling limb (decreasing), or stable based on historical data from S3.
"""

import logging
from dataclasses import dataclass
from datetime import datetime
from typing import Optional

import numpy as np

from src.utils.config import config
from src.utils.s3_client import S3Client

logger = logging.getLogger(__name__)


@dataclass
class TrendResult:
    """Result of trend analysis for a single site."""
    trend: str                      # "rising" | "falling" | "stable" | "unknown"
    trend_rate: float               # % change per hour
    hours_since_peak: Optional[float]  # Hours since recent peak (if falling)
    data_points: int                # Number of readings used


def load_historical_data(
    s3_client: S3Client,
    hours: int = 48
) -> tuple[dict[str, list[tuple[datetime, float]]], dict[str, list[tuple[datetime, float]]]]:
    """
    Load flow and temperature history from S3 snapshots for all sites.

    Args:
        s3_client: S3Client instance
        hours: Number of hours to look back

    Returns:
        Tuple of (flows, temps) dicts mapping site_id to list of (timestamp, value) tuples.
    """
    keys = s3_client.list_historical_snapshots(hours=hours)

    if not keys:
        logger.warning("No historical snapshots found in S3")
        return {}, {}

    logger.info(f"Loading {len(keys)} historical snapshots for trend detection")

    # site_id -> list of (timestamp, value)
    site_flows: dict[str, list[tuple[datetime, float]]] = {}
    site_temps: dict[str, list[tuple[datetime, float]]] = {}

    for key in keys:
        snapshot = s3_client.download_historical_snapshot(key)
        if snapshot is None:
            continue

        # Parse timestamp from key (live_output/history/YYYY-MM-DDTHHMM.json)
        filename = key.split("/")[-1]
        try:
            timestamp_str = filename.replace(".json", "")
            timestamp = datetime.strptime(timestamp_str, "%Y-%m-%dT%H%M")
        except ValueError:
            continue

        # Extract flow and temperature values for each site
        sites = snapshot.get("sites", {})
        for site_id, site_data in sites.items():
            flow = site_data.get("flow")
            if flow is not None:
                if site_id not in site_flows:
                    site_flows[site_id] = []
                site_flows[site_id].append((timestamp, float(flow)))
            
            temp = site_data.get("temperature_c")
            if temp is not None:
                if site_id not in site_temps:
                    site_temps[site_id] = []
                site_temps[site_id].append((timestamp, float(temp)))

    # Sort by timestamp
    for site_id in site_flows:
        site_flows[site_id].sort(key=lambda x: x[0])
    for site_id in site_temps:
        site_temps[site_id].sort(key=lambda x: x[0])

    logger.info(f"Loaded historical data: {len(site_flows)} sites with flow, {len(site_temps)} sites with temp")
    return site_flows, site_temps


# Backwards compatibility
def load_historical_flows(s3_client: S3Client, hours: int = 48) -> dict[str, list[tuple[datetime, float]]]:
    """Load flow history (backwards compatible wrapper)."""
    flows, _ = load_historical_data(s3_client, hours)
    return flows


def calculate_trend(
    flow_history: list[tuple[datetime, float]],
    rising_threshold: float = 5.0,
    falling_threshold: float = -5.0,
    min_data_points: int = 4
) -> TrendResult:
    """
    Calculate trend using linear regression on normalized flows.

    Algorithm:
    1. Normalize: (flow - median) / median * 100
    2. Linear regression: normalized_flow = slope * hours + intercept
    3. trend_rate = slope (% per hour)
    4. Find peak and calculate hours_since_peak
    5. Classify: rising (>threshold), falling (<threshold), stable (between)

    Args:
        flow_history: List of (timestamp, flow) tuples, sorted by time
        rising_threshold: % total change threshold for rising classification
        falling_threshold: % total change threshold for falling classification
        min_data_points: Minimum data points required for analysis

    Returns:
        TrendResult with trend classification and metrics.
    """
    data_points = len(flow_history)

    # Not enough data
    if data_points < min_data_points:
        return TrendResult(
            trend="unknown",
            trend_rate=0.0,
            hours_since_peak=None,
            data_points=data_points
        )

    # Extract timestamps and flows
    timestamps = [t for t, _ in flow_history]
    flows = np.array([f for _, f in flow_history])

    # Check for all identical flows
    if np.std(flows) < 1e-10:
        return TrendResult(
            trend="stable",
            trend_rate=0.0,
            hours_since_peak=None,
            data_points=data_points
        )

    # Calculate time in hours from first observation
    base_time = timestamps[0]
    hours_from_start = np.array([
        (t - base_time).total_seconds() / 3600.0 for t in timestamps
    ])

    # Total observation window
    total_hours = hours_from_start[-1] - hours_from_start[0]
    if total_hours < 0.1:  # Less than 6 minutes of data
        return TrendResult(
            trend="unknown",
            trend_rate=0.0,
            hours_since_peak=None,
            data_points=data_points
        )

    # Normalize flows: (flow - median) / median * 100
    median_flow = np.median(flows)
    if median_flow < 1e-10:  # Avoid division by zero
        return TrendResult(
            trend="unknown",
            trend_rate=0.0,
            hours_since_peak=None,
            data_points=data_points
        )

    normalized_flows = (flows - median_flow) / median_flow * 100

    # Linear regression: normalized = slope * hours + intercept
    # Using numpy's polyfit (degree 1)
    slope, intercept = np.polyfit(hours_from_start, normalized_flows, 1)

    trend_rate = float(slope)

    # Total change over observation period
    total_change = trend_rate * total_hours

    # Find peak and calculate hours_since_peak (for falling limb)
    peak_idx = np.argmax(flows)
    peak_time = timestamps[peak_idx]
    now = timestamps[-1]
    hours_since_peak = (now - peak_time).total_seconds() / 3600.0

    # Classify trend
    if total_change >= rising_threshold:
        trend = "rising"
        hours_since_peak_result = None  # Not relevant for rising
    elif total_change <= falling_threshold:
        trend = "falling"
        hours_since_peak_result = hours_since_peak if hours_since_peak > 0.5 else None
    else:
        trend = "stable"
        hours_since_peak_result = None

    return TrendResult(
        trend=trend,
        trend_rate=round(trend_rate, 3),
        hours_since_peak=round(hours_since_peak_result, 1) if hours_since_peak_result else None,
        data_points=data_points
    )


@dataclass
class CombinedTrendResult:
    """Combined flow and temperature trend results."""
    # Flow trend
    trend: str
    trend_rate: float
    hours_since_peak: Optional[float]
    data_points: int
    # Temperature trend
    temp_trend: str
    temp_trend_rate: float
    temp_data_points: int


def detect_all_trends(
    current_flows: dict[str, float],
    current_temps: Optional[dict[str, float]] = None,
    s3_client: Optional[S3Client] = None,
    hours: int = None
) -> dict[str, CombinedTrendResult]:
    """
    Run trend detection for all sites (flow and temperature).

    Args:
        current_flows: Dict mapping site_id to current flow value
        current_temps: Dict mapping site_id to current temperature (Celsius)
        s3_client: S3Client instance (created if not provided)
        hours: Hours to look back (default: from config)

    Returns:
        Dict mapping site_id to CombinedTrendResult.
    """
    if hours is None:
        hours = config.trend.window_hours

    if s3_client is None:
        s3_client = S3Client()

    if current_temps is None:
        current_temps = {}

    # Load historical data from S3
    try:
        historical_flows, historical_temps = load_historical_data(s3_client, hours=hours)
    except Exception as e:
        logger.warning(f"Failed to load historical data for trend detection: {e}")
        return {}

    results = {}
    now = datetime.utcnow()

    for site_id, current_flow in current_flows.items():
        # Get historical flow data for this site
        flow_history = historical_flows.get(site_id, [])
        if current_flow is not None:
            flow_history.append((now, current_flow))

        # Calculate flow trend
        flow_trend = calculate_trend(
            flow_history,
            rising_threshold=config.trend.rising_threshold,
            falling_threshold=config.trend.falling_threshold,
            min_data_points=config.trend.min_data_points
        )

        # Get historical temp data and calculate temp trend
        temp_history = historical_temps.get(site_id, [])
        current_temp = current_temps.get(site_id)
        if current_temp is not None:
            temp_history.append((now, current_temp))

        # Temperature uses smaller thresholds (degrees C, not %)
        temp_trend = calculate_trend(
            temp_history,
            rising_threshold=1.0,  # 1°C total change
            falling_threshold=-1.0,
            min_data_points=config.trend.min_data_points
        )

        results[site_id] = CombinedTrendResult(
            trend=flow_trend.trend,
            trend_rate=flow_trend.trend_rate,
            hours_since_peak=flow_trend.hours_since_peak,
            data_points=flow_trend.data_points,
            temp_trend=temp_trend.trend,
            temp_trend_rate=temp_trend.trend_rate,
            temp_data_points=temp_trend.data_points
        )

    logger.info(f"Calculated trends for {len(results)} sites")

    # Log summary statistics
    flow_trends = [r.trend for r in results.values()]
    temp_trends = [r.temp_trend for r in results.values()]
    
    logger.info(
        f"Flow trend summary: {flow_trends.count('rising')} rising, "
        f"{flow_trends.count('falling')} falling, {flow_trends.count('stable')} stable"
    )
    logger.info(
        f"Temp trend summary: {temp_trends.count('rising')} warming, "
        f"{temp_trends.count('falling')} cooling, {temp_trends.count('stable')} stable"
    )

    return results
