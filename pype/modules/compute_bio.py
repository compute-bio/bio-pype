"""compute.bio API testing and listener module.

This module provides CLI commands for:
- Testing compute.bio API connectivity and credentials (--test)
- Running a persistent listener daemon that polls for commands (--run)

Example:
    pype compute-bio --test              # Test API connectivity
    pype compute-bio --run               # Run listener daemon
"""

import os
import socket
import sys
import time
from pathlib import Path

from pype.__config__ import COMPUTE_BIO_API_URL, COMPUTE_BIO_TOKEN, PYPE_LOGDIR
from pype.argparse import ArgumentParser, _SubParsersAction
from pype.logger import PypeLogger
from pype.modules import create_module_parser
from pype.utils.compute_bio_api import ComputeBioAPIClient


def _create_minimal_profile():
    """Create a minimal profile object for compute-bio mode.

    Since compute-bio doesn't need a real profile, we create a minimal
    object with __name__ and __path__ attributes for PypeLogger.

    Returns:
        Object with __name__ and __path__ attributes
    """

    class MinimalProfile:
        def __init__(self):
            self.__name__ = "compute-bio"
            self.__path__ = "/dev/null"

    return MinimalProfile()


def add_parser(parser: _SubParsersAction, module_name: str) -> ArgumentParser:
    """Add compute-bio command parser.

    Args:
        parser: Parent parser's subparsers
        module_name: Name of this module

    Returns:
        Parser for compute-bio commands
    """
    return create_module_parser(parser, module_name)


def compute_bio_args(parser, argv, profile):
    """Parse and handle compute-bio arguments.

    Args:
        parser: ArgumentParser instance
        argv: Command line arguments
        profile: Profile name
    """
    parser.add_argument(
        "--test",
        action="store_true",
        help="Test API connectivity and credentials",
    )
    parser.add_argument(
        "--run",
        action="store_true",
        help="Run persistent listener daemon",
    )
    parser.add_argument(
        "--log",
        dest="log",
        type=str,
        default=PYPE_LOGDIR,
        help=f"Path for logs. Default: {PYPE_LOGDIR}",
    )

    args = parser.parse_args(argv)

    # Setup logging with minimal profile if not provided
    log_profile = profile if profile else _create_minimal_profile()
    log = PypeLogger("compute_bio", args.log, log_profile)
    # Note: PypeLogger already creates the main logger, use it directly
    cblog = log

    if args.test:
        test_api_connection(cblog)
    elif args.run:
        run_listener_daemon(cblog)
    else:
        parser.print_help()


def compute_bio(subparsers, module_name, argv, profile):
    """Main compute_bio command entry point.

    Args:
        subparsers: Parent parser's subparsers
        module_name: Name of this module
        argv: Command line arguments
        profile: Profile name
    """
    args = compute_bio_args(add_parser(subparsers, module_name), argv, profile)
    return args


def test_api_connection(queuelog):
    """Test compute.bio API connectivity and credentials (handshake only).

    This performs a simple connectivity test without creating any pipelines
    or permanent records in the database. It's just a "hello" handshake.

    Args:
        queuelog: Logger object
    """
    queuelog.log.info("=" * 80)
    queuelog.log.info("Testing compute.bio API Connection (Handshake)")
    queuelog.log.info("=" * 80)

    # Check environment variables
    if not COMPUTE_BIO_API_URL:
        queuelog.log.error("COMPUTE_BIO_API_URL not set")
        queuelog.log.error(
            "Please set: export COMPUTE_BIO_API_URL=http://app.compute.bio"
        )
        sys.exit(1)

    if not COMPUTE_BIO_TOKEN:
        queuelog.log.error("COMPUTE_BIO_TOKEN not set")
        queuelog.log.error("Please set: export COMPUTE_BIO_TOKEN=your_token_here")
        sys.exit(1)

    queuelog.log.info(f"API URL: {COMPUTE_BIO_API_URL}")
    queuelog.log.info(
        f"Token: {COMPUTE_BIO_TOKEN[:10]}..."
        if len(COMPUTE_BIO_TOKEN) > 10
        else f"Token: {COMPUTE_BIO_TOKEN}"
    )

    # Initialize API client
    try:
        api_client = ComputeBioAPIClient(
            api_url=COMPUTE_BIO_API_URL,
            token=COMPUTE_BIO_TOKEN,
            queuelog=queuelog,
            pipeline_name="compute-bio-handshake",
            timeout=10,
        )
        queuelog.log.info("API client initialized")
    except Exception as e:
        queuelog.log.error(f"Failed to initialize API client: {e}")
        sys.exit(1)

    # Test simple connectivity using the health check endpoint (no auth required)
    queuelog.log.info("\nTesting API connectivity (simple handshake)...")
    try:
        import json
        from urllib.error import HTTPError, URLError
        from urllib.request import Request, urlopen

        # Use the health check endpoint which doesn't require authentication
        url = f"{api_client.api_url}/health/"
        request = Request(url, method="GET")

        try:
            with urlopen(request, timeout=10) as response:
                response_data = json.loads(response.read().decode("utf-8"))
                queuelog.log.info("Handshake successful - API is responsive")
                queuelog.log.info(f"  Status: {response_data.get('status')}")
                queuelog.log.info(f"  Message: {response_data.get('message')}")
                queuelog.log.info("\n" + "=" * 80)
                queuelog.log.info(
                    "Handshake complete! compute.bio API is accessible and responding."
                )
                queuelog.log.info("=" * 80)
                sys.exit(0)
        except HTTPError as e:
            if e.code == 404:
                queuelog.log.error(
                    "Health check endpoint not found (API version mismatch?)"
                )
                sys.exit(1)
            else:
                queuelog.log.error(f"HTTP {e.code}: {e.reason}")
                sys.exit(1)

    except URLError as e:
        queuelog.log.error(f"Cannot reach API at {api_client.api_url}: {e.reason}")
        sys.exit(1)
    except Exception as e:
        queuelog.log.error(f"Handshake failed: {e}")
        sys.exit(1)


def run_listener_daemon(queuelog):
    """Run persistent listener daemon that monitors compute.bio for commands.

    NOTE: This daemon is meant to run on the same system where bio_pype pipelines
    are executed. It doesn't create fake pipelines. Instead:

    1. When a real pipeline runs and registers with compute.bio, it gets a worker_id
    2. The daemon monitors compute.bio for any commands sent to pipelines on this system
    3. Commands are handled automatically (log requests, etc.)

    The daemon will show 404 errors until actual pipelines register and send commands.
    This is normal and expected behavior.

    What happens in the UI:
    ========================
    When you send a command from the UI (e.g., "Get Logs" for a completed pipeline):

    1. UI creates a WorkerCommand with status=PENDING in the database
    2. Daemon polls /api/v1/inactive-workers/commands/ every 10 seconds
    3. Daemon receives the command, logs it, and:
       - Acknowledges it (status → ACKNOWLEDGED) so it won't be polled again
       - Processes it based on command type (get_snippet_logs, cancel, etc.)
       - Marks it COMPLETED (or FAILED) with results/status
    4. UI can poll /api/v1/pipelines/<id>/commands/<cmd_id>/ to get the result
    5. Once COMPLETED, the command is no longer in the queue

    To see this in action:
    - Watch daemon logs: tail -f ~/.bio_pype/logs/compute_bio/compute_bio.log
    - Send a command from compute.bio UI
    - Daemon should log: "Command X: <type>" and "Poll N complete: Processed X command(s)"

    Args:
        queuelog: Logger object
    """

    queuelog.log.info("=" * 80)
    queuelog.log.info("Starting compute.bio Listener Daemon")
    queuelog.log.info("=" * 80)

    # Check if another daemon is already running on this machine
    # This prevents accidental double-running which could cause race conditions
    hostname = socket.gethostname()
    lock_file = f"/tmp/pype_compute_bio_daemon_{hostname}.lock"
    try:
        lock_fd = os.open(lock_file, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        os.close(lock_fd)
        queuelog.log.info(f"Daemon lock acquired for {hostname}")
    except FileExistsError:
        queuelog.log.error(f"ERROR: Another daemon already running on {hostname}")
        queuelog.log.error(f"Lock file: {lock_file}")
        queuelog.log.error("Only one daemon should run per machine")
        sys.exit(1)

    # Check environment variables
    if not COMPUTE_BIO_API_URL or not COMPUTE_BIO_TOKEN:
        queuelog.log.error("COMPUTE_BIO_API_URL or COMPUTE_BIO_TOKEN not set")
        queuelog.log.error("Please set environment variables to enable API integration")
        sys.exit(1)

    queuelog.log.info(f"API URL: {COMPUTE_BIO_API_URL}")
    queuelog.log.info(
        "\nNOTE: This daemon monitors for commands from registered pipelines."
    )
    queuelog.log.info(
        "It will start handling commands once pipelines register with compute.bio."
    )
    queuelog.log.info("Press Ctrl+C to stop.\n")
    queuelog.log.info("=" * 80 + "\n")

    # Initialize API client
    try:
        api_client = ComputeBioAPIClient(
            api_url=COMPUTE_BIO_API_URL,
            token=COMPUTE_BIO_TOKEN,
            queuelog=queuelog,
            pipeline_name="compute-bio-listener",
            timeout=10,
        )
        queuelog.log.info("API client initialized")
    except Exception as e:
        queuelog.log.error(f"Failed to initialize API client: {e}")
        sys.exit(1)

    # This daemon actively monitors for commands from registered pipelines
    # It polls the API periodically and logs any activity

    queuelog.log.info(
        "Daemon is running and monitoring for commands from registered pipelines."
    )
    queuelog.log.info("Polling every 10 seconds for activity.")
    queuelog.log.info("Waiting for pipelines to register with compute.bio API...\n")
    queuelog.log.info("=" * 80)
    queuelog.log.info("Command Processing Flow:")
    queuelog.log.info(
        "  1. Poll /api/v1/inactive-workers/commands/ for PENDING commands"
    )
    queuelog.log.info("  2. For each command: ACK → PROCESS → COMPLETE")
    queuelog.log.info("  3. Acknowledged commands won't appear on next poll")
    queuelog.log.info("  4. Completed commands are removed from the queue")
    queuelog.log.info("=" * 80 + "\n")

    poll_interval = 10  # Poll more frequently so you see activity
    iteration = 0

    try:
        while True:
            iteration += 1

            try:
                # Log every poll so you can see daemon is active
                queuelog.log.info(
                    f"[Poll {iteration}] Checking for inactive workers with commands..."
                )

                # Query for inactive workers that have pending commands
                # Active workers will poll for their own commands
                # This daemon handles commands for workers that are no longer actively polling
                try:
                    response = api_client._make_request(
                        "GET", "inactive-workers/commands/"
                    )
                    if response is not None:
                        inactive_workers = response.get("inactive_workers", [])
                        count = response.get("count", 0)
                        queuelog.log.debug(
                            f"  API Response: count={count}, inactive_workers={len(inactive_workers)}"
                        )

                        if count > 0:
                            queuelog.log.info(
                                f"  Found {count} inactive worker(s) with pending commands:"
                            )
                            processed_count = 0
                            for worker in inactive_workers:
                                worker_id = worker.get("worker_id")
                                pipeline_id = worker.get("pipeline_id")
                                commands_count = len(worker.get("commands", []))
                                queuelog.log.info(
                                    f"    - Worker {worker_id} (Pipeline {pipeline_id}): {commands_count} command(s)"
                                )

                                # Get yaml_path from worker data for log processing
                                yaml_path = worker.get("yaml_path")

                                # Process each command
                                for cmd in worker.get("commands", []):
                                    cmd_type = cmd.get("command_type")
                                    cmd_id = cmd.get("id")
                                    queuelog.log.info(
                                        f"      Command {cmd_id}: {cmd_type}"
                                    )

                                    # Acknowledge so it won't be re-polled on next cycle
                                    try:
                                        api_client._make_request(
                                            "POST",
                                            f"workers/{worker_id}/commands/{cmd_id}/ack/",
                                        )
                                        queuelog.log.debug("        Acknowledged")
                                    except Exception as e:
                                        queuelog.log.error(
                                            f"        Failed to acknowledge: {str(e)[:100]}"
                                        )

                                    # Try to process command if we have pipeline info
                                    if cmd_type == "get_snippet_logs" and yaml_path:
                                        try:
                                            if yaml_path and Path(yaml_path).exists():
                                                queuelog.log.debug(
                                                    f"        → Processing get_snippet_logs using {yaml_path}"
                                                )

                                                # Parse command message to get task_id and log_type
                                                cmd_message = cmd.get("message", "{}")
                                                try:
                                                    import json

                                                    cmd_params = (
                                                        json.loads(cmd_message)
                                                        if isinstance(cmd_message, str)
                                                        else cmd_message
                                                    )
                                                except:
                                                    cmd_params = {}

                                                task_id = cmd_params.get(
                                                    "task_id"
                                                ) or cmd_params.get("snippet_run_id")
                                                log_type = cmd_params.get(
                                                    "log_type", "stderr"
                                                )

                                                if task_id:
                                                    # Use api_client's log processing method
                                                    log_result = api_client.process_log_command(
                                                        {
                                                            "snippet_run_id": task_id,
                                                            "log_file": log_type,
                                                            "follow_mode": False,
                                                        },
                                                        Path(yaml_path),
                                                    )

                                                    # Mark command as completed with results
                                                    # Use worker_id from the command (not daemon's worker_id)
                                                    complete_payload = {
                                                        "success": log_result.get(
                                                            "status"
                                                        )
                                                        in ["ok", "empty"],
                                                        "result": log_result,
                                                    }
                                                    api_client._make_request(
                                                        "POST",
                                                        f"workers/{worker_id}/commands/{cmd_id}/complete/",
                                                        complete_payload,
                                                    )
                                                    queuelog.log.info(
                                                        f"        Processed logs for task {task_id}"
                                                    )
                                                else:
                                                    queuelog.log.debug(
                                                        "        No task_id in command message"
                                                    )
                                            else:
                                                queuelog.log.debug(
                                                    f"        Runtime file not found: {yaml_path}"
                                                )
                                        except Exception as e:
                                            queuelog.log.error(
                                                f"        Error processing logs: {str(e)[:200]}"
                                            )

                                    processed_count += 1

                            # Summary of this poll
                            queuelog.log.info(
                                f"  Poll {iteration} complete: Processed {processed_count} command(s)"
                            )
                        else:
                            queuelog.log.debug(
                                "  (No inactive workers with pending commands)"
                            )
                    else:
                        queuelog.log.info(
                            "  API returned None (auth error or endpoint not found)"
                        )
                except Exception as e:
                    queuelog.log.info(
                        f"  Error querying inactive workers: {str(e)[:200]}"
                    )

            except Exception as e:
                queuelog.log.error(f"Error during monitoring: {e}")

            # Sleep in small increments for responsive shutdown
            for _ in range(poll_interval):
                time.sleep(1)

    except KeyboardInterrupt:
        queuelog.log.info("\n" + "=" * 80)
        queuelog.log.info("Shutdown requested (Ctrl+C)")
        queuelog.log.info("Listener daemon stopped")
        queuelog.log.info("=" * 80)
        sys.exit(0)
    except Exception as e:
        queuelog.log.error(f"Fatal error: {e}")
        sys.exit(1)
