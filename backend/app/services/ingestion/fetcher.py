import httpx

MAX_REDIRECTS = 5
MAX_PAGE_BYTES = 5 * 1024 * 1024


class FetchNotAllowedError(ValueError):
    """The URL (or a redirect target) is not on the allowed hosts list."""


def check_url_allowed(url: str, allowed_hosts: list[str]) -> None:
    parsed = httpx.URL(url)
    if parsed.scheme != "https" or parsed.host not in allowed_hosts:
        raise FetchNotAllowedError(f"Only https URLs on these hosts can be ingested: {', '.join(allowed_hosts)}")


async def fetch_page(url: str, allowed_hosts: list[str] | None = None) -> str:
    """
    Fetch a web page and return its HTML content.

    With allowed_hosts, the URL and every redirect target must be https on one of those hosts,
    so user-supplied URLs can't reach internal services.
    """

    headers = {
        "User-Agent" : "ACSRP-Documentation-Ingestion/1.0"
    }

    timeout = httpx.Timeout(30)

    async with httpx.AsyncClient(
        headers= headers,
        timeout= timeout,
        # Redirects are followed below so each target can be checked
        follow_redirects= False
    ) as client :
        for _ in range(MAX_REDIRECTS + 1):
            if allowed_hosts is not None:
                check_url_allowed(url, allowed_hosts)

            response = await client.get(url)

            if response.is_redirect and response.next_request is not None:
                url = str(response.next_request.url)
                continue

            response.raise_for_status()

            if len(response.content) > MAX_PAGE_BYTES:
                raise ValueError(f"Page is larger than {MAX_PAGE_BYTES // (1024 * 1024)} MB")

            return response.text

        raise httpx.TooManyRedirects(f"More than {MAX_REDIRECTS} redirects", request=response.request)
