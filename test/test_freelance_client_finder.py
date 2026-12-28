import unittest
from datetime import datetime, timezone
import sqlite3
import csv
from tempfile import TemporaryDirectory
from pathlib import Path
from unittest.mock import call, patch

from src.freelance_client_finder import (
    is_eligible,
    load_manual_csv,
    parse_twine_listings,
    run_watch,
    save_leads,
)


class FreelanceClientFinderTests(unittest.TestCase):
    def setUp(self):
        self.cutoff = datetime(2026, 12, 1, tzinfo=timezone.utc)
        self.project = {
            "client": {"country": "United States", "city": "Austin"},
            "item_type": "job",
            "project_type": "fixed_price",
            "open": True,
            "title": "Build a booking website",
            "proj_desc": "A one-off website project.",
            "posted_dt": "2026-12-20 12:00:00",
        }

    def test_includes_open_freelance_project_in_selected_country(self):
        self.assertTrue(is_eligible(self.project, {"United States"}, self.cutoff))

    def test_excludes_full_time_language(self):
        self.project["proj_desc"] = "This is a full-time position."
        self.assertFalse(is_eligible(self.project, {"United States"}, self.cutoff))

    def test_excludes_country_mismatch_or_closed_project(self):
        self.assertFalse(is_eligible(self.project, {"United Kingdom"}, self.cutoff))
        self.project["open"] = False
        self.assertFalse(is_eligible(self.project, {"United States"}, self.cutoff))

    def test_excludes_old_or_non_project_listing(self):
        self.project["posted_dt"] = "2026-11-30 12:00:00"
        self.assertFalse(is_eligible(self.project, {"United States"}, self.cutoff))
        self.project["posted_dt"] = "2026-12-20 12:00:00"
        self.project["project_type"] = "permanent"
        self.assertFalse(is_eligible(self.project, {"United States"}, self.cutoff))

    @patch("src.freelance_client_finder.time.sleep", side_effect=[None, KeyboardInterrupt])
    @patch("src.freelance_client_finder.run_scan", return_value=0)
    def test_watch_repeats_and_stops_cleanly(self, mock_scan, mock_sleep):
        result = run_watch({"United States"}, 30, None, None, "all", 1)
        self.assertEqual(result, 0)
        self.assertEqual(mock_scan.call_count, 2)
        self.assertEqual(mock_sleep.call_args_list, [call(60), call(60)])

    def test_twine_parser_finds_recent_contract_and_excludes_full_time(self):
        page = """
        <article data-job-id="1">
          <a href="/projects/uk-web-project">Build a booking website</a>
          <span>Posted 2 days ago</span>
          <span>London, United Kingdom</span>
          <p>Freelance contract to build a booking page.</p>
        </article>
        <article data-job-id="2">
          <a href="/projects/us-fulltime">Full-time developer</a>
          <span>Posted today</span>
          <span>New York, United States</span>
          <p>Full-time position on a contract basis.</p>
        </article>
        """
        leads = parse_twine_listings(
            page,
            {"United Kingdom", "United States"},
            self.cutoff,
        )
        self.assertEqual(len(leads), 1)
        self.assertEqual(leads[0]["source"], "Twine")
        self.assertEqual(leads[0]["country"], "United Kingdom")
        self.assertEqual(leads[0]["title"], "Build a booking website")

    def test_manual_csv_import_filters_and_labels_source(self):
        with TemporaryDirectory() as temporary_directory:
            path = Path(temporary_directory) / "fiverr.csv"
            with path.open("w", encoding="utf-8", newline="") as output_file:
                writer = csv.DictWriter(
                    output_file,
                    fieldnames=(
                        "country",
                        "title",
                        "project_type",
                        "posted_at",
                        "project_url",
                        "description",
                    ),
                )
                writer.writeheader()
                writer.writerow(
                    {
                        "country": "UK",
                        "title": "Build a small website",
                        "project_type": "fixed price",
                        "posted_at": "2026-12-20",
                        "project_url": "https://example.test/brief/1",
                        "description": "One-off website project.",
                    }
                )
            leads = load_manual_csv(
                path,
                "Fiverr",
                {"United Kingdom"},
                self.cutoff,
            )
        self.assertEqual(len(leads), 1)
        self.assertEqual(leads[0]["source"], "Fiverr")
        self.assertEqual(leads[0]["project_type"], "fixed_price")

    def test_database_upserts_by_project_url(self):
        lead = {
            "project_url": "https://example.test/project/1",
            "country": "United States",
            "city": "Austin",
            "title": "First title",
            "project_type": "fixed_price",
            "budget": "USD 500",
            "posted_at": "2026-12-20 12:00:00",
            "proposal_count": 1,
            "description": "First description",
        }
        with TemporaryDirectory() as temporary_directory:
            database_path = Path(temporary_directory) / "leads.sqlite3"
            save_leads(database_path, [lead])
            lead["title"] = "Updated title"
            save_leads(database_path, [lead])

            connection = sqlite3.connect(database_path)
            try:
                count, title, first_seen, last_seen = connection.execute(
                    """
                    SELECT COUNT(*), title, first_seen_at, last_seen_at
                    FROM freelance_projects
                    """
                ).fetchone()
            finally:
                connection.close()

        self.assertEqual(count, 1)
        self.assertEqual(title, "Updated title")
        self.assertTrue(first_seen)
        self.assertTrue(last_seen)

    def test_database_migrates_existing_table_without_losing_first_seen(self):
        lead = {
            "source": "Twine",
            "project_url": "https://example.test/project/old",
            "country": "United Kingdom",
            "city": "London",
            "title": "Updated project",
            "project_type": "contract",
            "budget": "GBP 500",
            "posted_at": "2026-12-20",
            "proposal_count": "",
            "description": "Updated description",
        }
        with TemporaryDirectory() as temporary_directory:
            database_path = Path(temporary_directory) / "existing.sqlite3"
            connection = sqlite3.connect(database_path)
            try:
                connection.execute(
                    """
                    CREATE TABLE freelance_projects (
                        project_url TEXT PRIMARY KEY,
                        country TEXT NOT NULL,
                        city TEXT NOT NULL,
                        title TEXT NOT NULL,
                        project_type TEXT NOT NULL,
                        budget TEXT NOT NULL,
                        posted_at TEXT NOT NULL,
                        proposal_count TEXT NOT NULL,
                        description TEXT NOT NULL,
                        first_seen_at TEXT NOT NULL,
                        last_seen_at TEXT NOT NULL
                    )
                    """
                )
                connection.execute(
                    """
                    INSERT INTO freelance_projects VALUES (
                        ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
                    )
                    """,
                    (
                        lead["project_url"],
                        lead["country"],
                        lead["city"],
                        "Old project",
                        lead["project_type"],
                        lead["budget"],
                        lead["posted_at"],
                        "",
                        "Old description",
                        "original-first-seen",
                        "old-last-seen",
                    ),
                )
                connection.commit()
            finally:
                connection.close()

            save_leads(database_path, [lead])
            connection = sqlite3.connect(database_path)
            try:
                row = connection.execute(
                    """
                    SELECT source, title, first_seen_at
                    FROM freelance_projects WHERE project_url = ?
                    """,
                    (lead["project_url"],),
                ).fetchone()
            finally:
                connection.close()

        self.assertEqual(row, ("Twine", "Updated project", "original-first-seen"))


if __name__ == "__main__":
    unittest.main()
