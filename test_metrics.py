#!/usr/bin/env python3
"""
Simple script to test and display Prometheus metrics from the vCenter CSI Driver.
"""

import requests
import sys
import argparse
from urllib.parse import urljoin


def test_metrics_endpoint(base_url="http://localhost:8000"):
    """Test the metrics endpoint and display results."""
    
    metrics_url = urljoin(base_url, "/metrics")
    health_url = urljoin(base_url, "/health")
    
    print(f"Testing vCenter CSI Driver Prometheus Metrics")
    print(f"=" * 60)
    print()
    
    # Test health endpoint
    print(f"Testing health endpoint: {health_url}")
    try:
        response = requests.get(health_url, timeout=5)
        if response.status_code == 200:
            print(f"✓ Health check passed: {response.json()}")
        else:
            print(f"✗ Health check failed with status {response.status_code}")
    except requests.exceptions.ConnectionError:
        print(f"✗ Failed to connect to {base_url}")
        return False
    except Exception as e:
        print(f"✗ Error: {e}")
        return False
    
    print()
    
    # Test metrics endpoint
    print(f"Testing metrics endpoint: {metrics_url}")
    try:
        response = requests.get(metrics_url, timeout=5)
        if response.status_code == 200:
            print(f"✓ Metrics endpoint returned {len(response.text)} bytes")
            print(f"✓ Content-Type: {response.headers.get('Content-Type')}")
            print()
            print("Sample metrics:")
            print("-" * 60)
            
            # Parse and display metrics
            lines = response.text.strip().split('\n')
            
            # Show summary metrics (skip comments and TYPE definitions)
            metric_lines = [line for line in lines if line and not line.startswith('#')]
            
            if metric_lines:
                # Show first 10 metric lines and last 10
                print("First metrics:")
                for line in metric_lines[:10]:
                    print(f"  {line}")
                
                if len(metric_lines) > 20:
                    print(f"  ... ({len(metric_lines) - 20} more metrics)")
                    print("Last metrics:")
                    for line in metric_lines[-10:]:
                        print(f"  {line}")
                else:
                    for line in metric_lines[10:]:
                        print(f"  {line}")
                
                print()
                print(f"Total metrics lines: {len(metric_lines)}")
            else:
                print("  No metrics yet (this is normal on startup)")
        else:
            print(f"✗ Metrics endpoint failed with status {response.status_code}")
            return False
    except requests.exceptions.ConnectionError:
        print(f"✗ Failed to connect to {base_url}")
        return False
    except Exception as e:
        print(f"✗ Error: {e}")
        return False
    
    print()
    print("=" * 60)
    print("✓ Metrics endpoint is working correctly!")
    return True


def display_metrics(base_url="http://localhost:8000"):
    """Display raw metrics output."""
    metrics_url = urljoin(base_url, "/metrics")
    
    try:
        response = requests.get(metrics_url, timeout=5)
        if response.status_code == 200:
            print(response.text)
        else:
            print(f"Error: Metrics endpoint returned status {response.status_code}")
            sys.exit(1)
    except requests.exceptions.ConnectionError:
        print(f"Error: Failed to connect to {base_url}")
        sys.exit(1)
    except Exception as e:
        print(f"Error: {e}")
        sys.exit(1)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Test vCenter CSI Driver Prometheus metrics endpoint"
    )
    parser.add_argument(
        "--url",
        default="http://localhost:8000",
        help="Base URL of the metrics server (default: http://localhost:8000)"
    )
    parser.add_argument(
        "--raw",
        action="store_true",
        help="Display raw metrics output instead of running tests"
    )
    
    args = parser.parse_args()
    
    if args.raw:
        display_metrics(args.url)
    else:
        success = test_metrics_endpoint(args.url)
        sys.exit(0 if success else 1)
