#!/usr/bin/env python3
"""
Web Crawler for Pricing Audit
Crawls a website to find text patterns (e.g., pricing).

Usage:
    python price_crawler.py [url] [options]

Arguments:
    url                     Target URL to crawl (default: ontariobreastfeedingclinic.ca)

Options:
    --patterns, -p FILE     CSV file containing search patterns
    --delay, -d SECONDS     Delay between requests in seconds (default: 1.0)
    --output, -o FILE       Output report filename (default: price_audit_report.txt)

Examples:
    python price_crawler.py
    python price_crawler.py https://example.com
    python price_crawler.py https://example.com --patterns search_terms.csv
    python price_crawler.py https://example.com -p prices.csv -d 2.0 -o report.txt

CSV Format:
    The patterns CSV file should have the following columns:
    - pattern (required): The text or regex pattern to search for
    - description (optional): Human-readable description of the pattern
    - is_regex (optional): Set to 'true' if pattern is a regex (default: false)

    Example CSV:
        pattern,description,is_regex
        $77,Physician consult price,false
        $120,Premium service,false
        \\$\\d+,Any dollar amount,true

    When is_regex is false, special characters are automatically escaped.
"""

import re
import csv
import time
import argparse
import requests
from bs4 import BeautifulSoup
from urllib.parse import urljoin, urlparse
from collections import defaultdict
from datetime import datetime
from pathlib import Path


# Default patterns used when no CSV is provided
DEFAULT_PATTERNS = [
    (r'\$77(?:\.00)?', 'Specific price $77'),
    (r'\$87(?:\.01)?', 'Specific price $87'),
    (r'\$120(?:\.00)?', 'Specific price $120'),
    (r'\$150(?:\.00)?', 'Specific price $150'),
    (r'\$250(?:\.00)?', 'Specific price $250'),
    (r'\$600(?:\.00)?', 'Specific price $600'),
    (r'\$20(?:\.00)?(?!\d)', 'Specific price $20'),
    (r'\$\d+(?:\.\d{2})?', 'Dollar amount'),
    (r'\+\s*HST', 'HST mention'),
    (r'plus\s+HST', 'HST mention'),
]


def load_patterns_from_csv(csv_path):
    r"""
    Load search patterns from a CSV file.

    Expected CSV format:
        pattern,description,is_regex
        $77,Physician consult price,false
        \$\d+,Any dollar amount,true

    The is_regex column is optional (defaults to false).
    """
    patterns = []

    with open(csv_path, 'r', encoding='utf-8') as f:
        reader = csv.DictReader(f)

        # Validate required columns
        if 'pattern' not in reader.fieldnames:
            raise ValueError("CSV must have a 'pattern' column")

        for row in reader:
            pattern = row['pattern'].strip()
            description = row.get('description', pattern).strip()
            is_regex = row.get('is_regex', 'false').strip().lower() in ('true', '1', 'yes')

            if not pattern:
                continue

            # If not regex, escape special characters for literal matching
            if not is_regex:
                regex_pattern = re.escape(pattern)
            else:
                regex_pattern = pattern

            # Validate the regex
            try:
                re.compile(regex_pattern)
                patterns.append((regex_pattern, description))
            except re.error as e:
                print(f"Warning: Invalid regex pattern '{pattern}': {e}")
                continue

    if not patterns:
        raise ValueError("No valid patterns found in CSV file")

    return patterns


class PriceCrawler:
    def __init__(self, base_url, patterns=None, delay=1.0):
        self.base_url = base_url
        self.domain = urlparse(base_url).netloc
        self.delay = delay
        self.visited = set()
        self.to_visit = set([base_url])
        self.results = defaultdict(list)  # url -> list of matches
        self.price_counts = defaultdict(int)  # price -> count

        # Use provided patterns or defaults
        self.patterns = patterns if patterns else DEFAULT_PATTERNS

        self.session = requests.Session()
        self.session.headers.update({
            'User-Agent': 'Mozilla/5.0 (compatible; PriceAuditBot/1.0; +audit)',
            'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
        })

    def is_internal_link(self, url):
        """Check if URL belongs to the target domain."""
        parsed = urlparse(url)
        return parsed.netloc == '' or parsed.netloc == self.domain

    def normalize_url(self, url, current_page):
        """Convert relative URLs to absolute and normalize."""
        # Join with current page to handle relative URLs
        full_url = urljoin(current_page, url)
        parsed = urlparse(full_url)

        # Remove fragments and normalize
        normalized = f"{parsed.scheme}://{parsed.netloc}{parsed.path}"

        # Remove trailing slash for consistency (except for root)
        if normalized.endswith('/') and len(parsed.path) > 1:
            normalized = normalized.rstrip('/')

        return normalized

    def extract_links(self, soup, current_url):
        """Extract all internal links from the page."""
        links = set()
        for anchor in soup.find_all('a', href=True):
            href = anchor['href']

            # Skip non-http links
            if href.startswith(('mailto:', 'tel:', 'javascript:', '#')):
                continue

            full_url = self.normalize_url(href, current_url)

            # Only include internal links
            if self.is_internal_link(full_url):
                # Skip file downloads
                if not any(full_url.lower().endswith(ext) for ext in
                          ['.pdf', '.doc', '.docx', '.jpg', '.jpeg', '.png', '.gif', '.zip']):
                    links.add(full_url)

        return links

    def get_context(self, text, match, context_chars=50):
        """Get surrounding context for a match."""
        start = max(0, match.start() - context_chars)
        end = min(len(text), match.end() + context_chars)

        context = text[start:end]
        # Clean up whitespace
        context = ' '.join(context.split())

        # Add ellipsis if truncated
        if start > 0:
            context = '...' + context
        if end < len(text):
            context = context + '...'

        return context

    def find_prices(self, soup, url):
        """Search for pricing patterns in page content."""
        # Get text content, excluding scripts and styles
        for element in soup(['script', 'style', 'meta', 'link']):
            element.decompose()

        text = soup.get_text(separator=' ')

        # Track matches to avoid duplicates
        found_matches = set()

        for pattern, pattern_type in self.patterns:
            for match in re.finditer(pattern, text, re.IGNORECASE):
                matched_text = match.group()
                context = self.get_context(text, match)

                # Create unique key for deduplication
                match_key = (matched_text.upper(), context[:30])
                if match_key not in found_matches:
                    found_matches.add(match_key)

                    self.results[url].append({
                        'price': matched_text,
                        'type': pattern_type,
                        'context': context
                    })
                    self.price_counts[matched_text.upper()] += 1

    def crawl_page(self, url):
        """Crawl a single page."""
        try:
            response = self.session.get(url, timeout=15)
            response.raise_for_status()

            soup = BeautifulSoup(response.text, 'html.parser')

            # Find prices on this page
            self.find_prices(soup, url)

            # Extract links for further crawling
            new_links = self.extract_links(soup, url)

            return new_links, response.status_code

        except requests.exceptions.HTTPError as e:
            print(f"  HTTP Error {e.response.status_code}: {url}")
            return set(), e.response.status_code
        except requests.exceptions.RequestException as e:
            print(f"  Request Error: {url} - {str(e)[:50]}")
            return set(), None

    def crawl(self):
        """Main crawl loop."""
        print(f"\n{'='*60}")
        print(f"Starting Price Audit Crawl")
        print(f"Target: {self.base_url}")
        print(f"{'='*60}\n")

        page_count = 0

        while self.to_visit:
            url = self.to_visit.pop()

            if url in self.visited:
                continue

            self.visited.add(url)
            page_count += 1

            print(f"[{page_count}] Crawling: {url}")

            new_links, status = self.crawl_page(url)

            if self.results[url]:
                print(f"    Found {len(self.results[url])} price mention(s)")

            # Add new links to queue
            for link in new_links:
                if link not in self.visited:
                    self.to_visit.add(link)

            # Be polite
            time.sleep(self.delay)

        return page_count

    def print_summary(self):
        """Print results summary to terminal."""
        print(f"\n{'='*60}")
        print("PRICE AUDIT RESULTS")
        print(f"{'='*60}\n")

        if not any(self.results.values()):
            print("No pricing text found on the site.")
            return

        # Pages with prices
        pages_with_prices = {url: matches for url, matches in self.results.items() if matches}

        print(f"Pages with pricing: {len(pages_with_prices)}")
        print(f"Total price mentions: {sum(len(m) for m in pages_with_prices.values())}")
        print()

        for url, matches in sorted(pages_with_prices.items()):
            print(f"\n{url}")
            print("-" * min(len(url), 60))
            for match in matches:
                print(f"  [{match['price']}] {match['context']}")

        print(f"\n{'='*60}")
        print("PRICE FREQUENCY SUMMARY")
        print(f"{'='*60}")
        for price, count in sorted(self.price_counts.items(), key=lambda x: -x[1]):
            print(f"  {price}: {count} occurrence(s)")

    def save_report(self, filename, page_count):
        """Save detailed report to file."""
        with open(filename, 'w', encoding='utf-8') as f:
            f.write("PRICE AUDIT REPORT\n")
            f.write("=" * 60 + "\n\n")
            f.write(f"Date/Time: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n")
            f.write(f"Target Site: {self.base_url}\n")
            f.write(f"Total Pages Crawled: {page_count}\n")

            pages_with_prices = {url: matches for url, matches in self.results.items() if matches}
            f.write(f"Pages with Pricing: {len(pages_with_prices)}\n")
            f.write(f"Total Price Mentions: {sum(len(m) for m in pages_with_prices.values())}\n")
            f.write("\n" + "=" * 60 + "\n")
            f.write("DETAILED FINDINGS BY PAGE\n")
            f.write("=" * 60 + "\n")

            if not pages_with_prices:
                f.write("\nNo pricing text found on the site.\n")
            else:
                for url, matches in sorted(pages_with_prices.items()):
                    f.write(f"\n\nURL: {url}\n")
                    f.write("-" * 60 + "\n")
                    for match in matches:
                        f.write(f"\n  Price: {match['price']}\n")
                        f.write(f"  Type: {match['type']}\n")
                        f.write(f"  Context: {match['context']}\n")

            f.write("\n\n" + "=" * 60 + "\n")
            f.write("PRICE FREQUENCY SUMMARY\n")
            f.write("=" * 60 + "\n\n")

            for price, count in sorted(self.price_counts.items(), key=lambda x: -x[1]):
                f.write(f"  {price}: {count} occurrence(s)\n")

            f.write("\n" + "=" * 60 + "\n")
            f.write("ALL PAGES CRAWLED\n")
            f.write("=" * 60 + "\n\n")
            for url in sorted(self.visited):
                has_prices = "* HAS PRICES" if self.results[url] else ""
                f.write(f"  {url} {has_prices}\n")


def main():
    parser = argparse.ArgumentParser(
        description='Crawl a website to find text patterns (e.g., pricing).',
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  python price_crawler.py
  python price_crawler.py https://example.com
  python price_crawler.py https://example.com --patterns search_terms.csv
  python price_crawler.py --patterns prices.csv --delay 2.0

CSV Format:
  pattern,description,is_regex
  $77,Physician consult,false
  $[0-9]+,Any dollar amount,true
        """
    )

    parser.add_argument(
        'url',
        nargs='?',
        default='https://ontariobreastfeedingclinic.ca',
        help='URL to crawl (default: ontariobreastfeedingclinic.ca)'
    )
    parser.add_argument(
        '--patterns', '-p',
        type=str,
        help='Path to CSV file containing search patterns'
    )
    parser.add_argument(
        '--delay', '-d',
        type=float,
        default=1.0,
        help='Delay between requests in seconds (default: 1.0)'
    )
    parser.add_argument(
        '--output', '-o',
        type=str,
        default='price_audit_report.txt',
        help='Output report filename (default: price_audit_report.txt)'
    )

    args = parser.parse_args()

    # Load patterns from CSV if provided
    patterns = None
    if args.patterns:
        csv_path = Path(args.patterns)
        if not csv_path.exists():
            print(f"Error: CSV file not found: {args.patterns}")
            return 1

        print(f"Loading patterns from: {args.patterns}")
        try:
            patterns = load_patterns_from_csv(csv_path)
            print(f"Loaded {len(patterns)} pattern(s)")
        except Exception as e:
            print(f"Error loading CSV: {e}")
            return 1
    else:
        print("Using default pricing patterns")

    # Run the crawler
    crawler = PriceCrawler(args.url, patterns=patterns, delay=args.delay)
    page_count = crawler.crawl()

    crawler.print_summary()
    crawler.save_report(args.output, page_count)
    print(f"\n\nDetailed report saved to: {args.output}")

    return 0


if __name__ == "__main__":
    exit(main())
