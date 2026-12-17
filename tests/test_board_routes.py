import json
from urllib.parse import urlsplit

import httpx
import pytest

from job_board.collector import collect_one
from job_board.discovery import load_sources
from job_board.http import Fetcher


@pytest.fixture(scope='module')
def sources():
    return {s.id: s for path in ('config/sources.yaml', 'config/employers.yaml') for s in load_sources(path)}


async def run(source, respond, tmp_path):
    fetch = Fetcher(cache_dir=str(tmp_path), pace=0)
    await fetch.client.aclose()

    def handle(request):
        if request.url.path == '/robots.txt':
            return httpx.Response(200, text='User-agent: *\nAllow: /')
        return respond(request)

    fetch.client = httpx.AsyncClient(transport=httpx.MockTransport(handle))
    try:
        return await collect_one(source, fetch)
    finally:
        await fetch.close()


async def test_remoteio_prioritizes_india_but_requires_active_detail_evidence(sources, tmp_path):
    source = sources['remoteio'].model_copy(update={'max_details': 3})
    urls = [f'https://remote.io/remote-jobs/data/{slug}' for slug in (
        'data-engineer-at-elsewhere-1', 'data-engineer-india-at-one-2',
        'data-engineer-india-at-two-3', 'data-engineer-india-at-three-4')]
    sitemap = '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">' + ''.join(
        f'<url><loc>{url}</loc></url>' for url in ['https://other.test/jobs/india-1', *urls, urls[1]]) + '</urlset>'
    pages = {source.url: sitemap,
             urls[1]: '<title>Data Engineer at One | Position Closed | Remote.io</title>',
             urls[2]: '<meta property="og:title" content="Data Engineer at Two (Remote in India) | Remote.io">',
             urls[3]: '<title>Data Engineer at Three (Remote in Canada) | Remote.io</title>'}
    result = await run(source, lambda r: httpx.Response(200, text=pages[str(r.url)]), tmp_path)
    assert result.status == 'partial' and result.jobs_seen == 2
    assert [(j.company, j.location, j.url) for j in result.jobs] == [('Two', 'India', urls[2])]


async def test_cutshort_public_title_fallback_without_structured_data(sources, tmp_path):
    source = sources['cutshort']
    path = '/job/Software-Engineer-Pune-Virtana-lrKAgRqJ'
    pages = {source.url: f'<a href="/job/linkedin.com/in/someone">Profile</a><a href="{path}">Software Engineer</a>',
             'https://cutshort.io' + path: '<title>Virtana is hiring Software Engineer job in Pune | Cutshort</title>'}
    result = await run(source, lambda r: httpx.Response(200, text=pages[str(r.url)]), tmp_path)
    assert not any('Detail failed' in warning for warning in result.warnings)
    assert [(j.title, j.company, j.location) for j in result.jobs] == [('Software Engineer', 'Virtana', 'Pune')]


async def test_startupjobs_overlap_attribution_and_location_footer(sources, tmp_path):
    source = sources['startupjobs']
    url = 'https://startup.jobs/engineering-acme-123?utm_source=rss'
    rss = f'''<rss><channel><item><title>Developer: Java at Acme</title><link>{url}</link>
        <guid>123</guid><description>Build systems.\n\nRemote, India · INR 100</description></item>
        <item><title>Software Engineer at Abroad</title><link>https://startup.jobs/abroad-456</link>
        <description>Serve customers in India.\n\nRemote, Canada</description></item></channel></rss>'''
    result = await run(source, lambda r: httpx.Response(200, text=rss), tmp_path)
    assert result.status == 'partial' and result.jobs_seen == 2
    job, = result.jobs
    assert (job.title, job.company, job.location) == ('Developer: Java', 'Acme', 'Remote, India')
    assert job.salary == {'text': 'INR 100'} and job.sources[0].url == url


async def test_buffer_role_restriction_overrides_global_hiring(sources, tmp_path):
    base = {'title': 'Engineering Manager, Growth', 'location': 'Remote', 'workplaceType': 'Remote',
            'jobUrl': 'https://jobs.ashbyhq.com/buffer/growth',
            'descriptionPlain': 'We hire and work from all over the world.'}
    restricted = {**base, 'title': 'Lead Security Engineer', 'jobUrl': 'https://jobs.ashbyhq.com/buffer/security',
                  'descriptionPlain': base['descriptionPlain'] + ' Only open to candidates based between UTC-3 and UTC+3.'}
    result = await run(sources['employer-buffer'], lambda r: httpx.Response(200, json={'jobs': [base, restricted]}), tmp_path)
    assert result.jobs_seen == 2 and [j.url for j in result.jobs] == [base['jobUrl']]


@pytest.mark.parametrize(('portal', 'link', 'heading'), [
    ('glassdoor', 'https://www.glassdoor.co.in/job-listing/java-job.htm?jl=123',
     'Acme hiring Java Developer Job in Pune | Glassdoor'),
    ('foundit', 'https://www.foundit.in/job/java-job-pune-123',
     'Java Developer with 2 - 5 Years of Experience at Acme in Pune'),
])
async def test_indexed_links_require_matching_job_hosts_and_ids(sources, portal, link, heading, monkeypatch, tmp_path):
    monkeypatch.setenv('SERPER_API_KEY', 'fixture-key')
    fake = link.replace(urlsplit(link).netloc, urlsplit(link).netloc + '.example.org')
    item = {'title': heading, 'link': link, 'snippet': 'Build reliable services.'}

    def response(request):
        assert request.method == 'POST' and str(request.url) == 'https://google.serper.dev/search'
        assert request.headers['X-API-KEY'] == 'fixture-key'
        assert 'fixture-key' not in request.content.decode()
        return httpx.Response(200, json={'organic': [
            {**item, 'link': fake}, {**item, 'link': sources[portal].url},
            {**item, 'link': link.replace('123', '456'), 'title': heading + ' | Position Closed'},
            {**item, 'link': link.replace('123', '789'), 'snippet': 'This job is no longer available.'},
            {**item, 'link': link.replace('123', '999'), 'title': heading.replace('Pune', '...')},
            item,
        ]})

    result = await run(sources[portal], response, tmp_path)
    assert result.status == 'partial' and result.jobs_seen == 1
    job, = result.jobs
    assert (job.title, job.company, job.location) == ('Java Developer', 'Acme', 'Pune')
    assert (job.url, job.sources[0].source_job_id) == (link, '123')
    assert job.experience == ('2 - 5 Years' if portal == 'foundit' else None)


@pytest.mark.parametrize('portal', ['glassdoor', 'foundit'])
async def test_missing_and_denied_index_credentials_are_not_published(sources, portal, monkeypatch, tmp_path):
    monkeypatch.delenv('SERPER_API_KEY', raising=False)
    result = await run(sources[portal], lambda r: pytest.fail('Missing key must skip requests'), tmp_path)
    assert result.status == 'blocked' and 'SERPER_API_KEY' in result.errors[0]
    monkeypatch.setenv('SERPER_API_KEY', 'fixture-key')
    result = await run(sources[portal], lambda r: httpx.Response(403, text=r.headers['X-API-KEY']), tmp_path)
    assert result.status == 'blocked' and 'fixture-key' not in json.dumps(result.summary())
