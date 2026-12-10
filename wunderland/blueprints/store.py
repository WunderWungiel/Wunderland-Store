import logging
from datetime import datetime, timezone
from xml.etree import ElementTree as ET
from xml.etree.ElementTree import Element, SubElement

from flask import Blueprint, Response, abort, g, request, session, flash, redirect, render_template, url_for

from .. import db, helpers
from .. import search as search_engine
from ..access import is_admin
from ..config import config
from ..reviews import MAX_REVIEW_LENGTH

store = Blueprint('store', __name__)
logger = logging.getLogger(__name__)

# The longest query the search form takes, after trimming.
MAX_QUERY_LENGTH = 200


@store.route("/content/<int:content_id>/rate", methods=['GET', 'POST'])
def rate(content_id):

    # Only a visible item can be rated, also by an admin looking at a hidden one.
    item = db.get_item(content_id)

    if not item:
        abort(404)

    if not g.user:
        return redirect(url_for('auth.login'))

    entry = db.get_rating_entry(content_id, g.user['id'])

    if request.method == 'GET':
        return render_template("rate.html", item=item, entry=entry,
                               selected_rating=entry['rating'] if entry else 0,
                               review_text=(entry['review_text'] if entry else '') or '',
                               max_review_length=MAX_REVIEW_LENGTH)

    rating = request.form.get('rating', type=int)
    # A form without the field (an older one) leaves the written review alone.
    keep = 'review_text' not in request.form
    text = ((entry['review_text'] if entry else '') or '') if keep else request.form.get('review_text', '')
    error = None

    if rating is None or not 1 <= rating <= 5:
        error = "Pick a rating from 1 to 5 stars."
    else:
        try:
            db.rate(rating, content_id=content_id, user_id=g.user['id'],
                    **({} if keep else {'review_text': text}))
        except ValueError as invalid:
            error = f"Your review was not saved: {invalid}."
        else:
            return redirect(url_for('.item', content_id=content_id))

    return render_template("rate.html", item=item, entry=entry, selected_rating=rating or 0,
                           review_text=text, error=error, max_review_length=MAX_REVIEW_LENGTH), 400


@store.route("/content/<int:content_id>/unrate", methods=['POST'])
def unrate(content_id):

    item = db.get_item(content_id)

    if not item:
        abort(404)

    if not g.user:
        return redirect(url_for('auth.login'))

    if request.form.get('confirm') != '1':
        flash("Tick the confirmation box to remove your rating and review.", "danger")
        return redirect(url_for('.rate', content_id=content_id))

    db.unrate(content_id, g.user['id'])
    return redirect(url_for('.item', content_id=content_id))


@store.route("/content/<int:content_id>/reviews")
@store.route("/content/<int:content_id>/reviews/<int:review_id>")
def reviews(content_id, review_id=None):

    item = db.get_item(content_id)

    if not item:
        abort(404)

    if review_id is None:
        reviews, pages, out_of_range = helpers.paginate(
            lambda offset, limit: db.get_public_reviews(content_id, offset, limit))
        if out_of_range:
            return out_of_range
    else:
        reviews, _ = db.get_public_reviews(content_id, 0, 1, review_id=review_id)
        if not reviews:
            abort(404)
        pages = None

    for review in reviews:
        review['report_url'] = helpers.review_report_mailto(item, review['id'])

    return render_template("reviews.html", item=item, reviews=reviews, pages=pages, review_id=review_id)


@store.route("/item/<int:content_id>")
def item(content_id):

    # Admins also see hidden items, e.g. one just approved with "approve and hide".
    item = db.get_item(content_id=content_id, include_hidden=is_admin())

    if not item:
        abort(404)

    if (g.user and g.user['role'] != 'admin') or not g.user:
        db.increment_counter(content_id)

    item['size'] = helpers.get_file_size(item)
    helpers.add_page_urls(item)
    item['report_url'] = helpers.report_mailto(item)

    # Public reviews only on a visible item, and only the newest three on this page.
    reviews, review_total = [], 0
    if item['visible']:
        reviews, review_total = db.get_public_reviews(content_id, 0, 3)
        for review in reviews:
            review['report_url'] = helpers.review_report_mailto(item, review['id'])

    platform_id = session.get('platform_id')
    recommended, _ = db.get_content(
        content_type_id=item['category']['type_id'],
        category_id=item['category']['id'],
        platforms=[platform_id] if platform_id else None,
        exclude_content_id=item['id'],
        random_order=True,
        limit=10
    )

    recommended = recommended or None

    item['meta_description'] = " ".join((item['description'] or "").split()) or (
        f"{item['title']} by {item['publisher']}, in {item['category']['name']} {item['content_type']['name'].lower()}"
    )

    open_update = db.get_open_update(g.user['id'], content_id) if g.user and item['visible'] else None
    return render_template("item.html", item=item, recommended=recommended, open_update=open_update,
                           reviews=reviews, review_total=review_total)


@store.route("/content/<int:content_id>/images")
def images(content_id):

    item = db.get_item(content_id, include_hidden=is_admin())

    if not item:
        abort(404)

    if not item['screenshots']:
        return redirect(url_for('.item', content_id=content_id))

    return render_template("images.html", item=helpers.add_page_urls(item))


@store.route("/content/<content_type_id>/browse")
def browse_categories(content_type_id):

    content_type = db.get_content_type_by_id(content_type_id)

    if not content_type:
        abort(404)

    categories = db.get_categories(
        content_type_id=content_type['id'],
        platform_id=g.platform['id'] if g.platform else None,
        only_with_content=True
    )

    return render_template("categories.html", content_type=content_type, categories=categories)


@store.route("/search")
def search():

    query = (request.args.get('query') or '').strip()
    order = request.args.get('order', type=int, default=-1)
    sort_order = "DESC" if order == -1 else "ASC"

    if not query:
        return render_template("search.html")

    if len(query) > MAX_QUERY_LENGTH:
        return render_template("search.html", query=query,
                               error=f"Search for at most {MAX_QUERY_LENGTH} characters."), 400

    # Relevance is a choice only when the engine is set up; without it, Updated stays the default.
    ranked = search_engine.web_client() is not None
    sort_fields = ({'relevance': {'label': "Relevance"}, **db.VALID_SORT_FIELDS} if ranked
                   else db.VALID_SORT_FIELDS)
    sort_by = request.args.get('sort')
    if sort_by not in sort_fields:
        sort_by = None
    selected_sort = sort_by or ('relevance' if ranked else 'updated_at')
    platform_id = g.platform['id'] if g.platform else None

    def database_page(**filters):
        # The title search, or the UID lookup, in PostgreSQL. Relevance has no meaning there.
        database_sort = selected_sort if selected_sort in db.VALID_SORT_FIELDS else 'updated_at'
        return lambda offset, limit: db.get_content(
            platforms=[platform_id] if platform_id else None,
            offset=offset,
            limit=limit,
            sort_by=database_sort,
            sort_order=sort_order,
            **filters
        )

    unavailable = False
    if helpers.UID.fullmatch(query):
        # A UID finds that item only, as an exact match, never by text.
        results, pages, out_of_range = helpers.paginate(database_page(uid=query))
    elif ranked:
        try:
            results, pages, out_of_range = helpers.paginate(
                lambda offset, limit: search_engine.fetch_web_results(
                    query, platform_id=platform_id, offset=offset, limit=limit, sort=selected_sort,
                    order=sort_order))
        except search_engine.SearchUnavailable as error:
            # Every page again from the database, so no page mixes the two or keeps the engine's total.
            logger.warning("Ranked search unavailable (%s); searching titles instead", error.code)
            unavailable = True
            results, pages, out_of_range = helpers.paginate(database_page(search=query))
            if selected_sort not in db.VALID_SORT_FIELDS:
                # Show the order the rows are in: the title search has no Relevance.
                selected_sort = 'updated_at'
    else:
        results, pages, out_of_range = helpers.paginate(database_page(search=query))

    if out_of_range:
        return out_of_range

    return render_template(
        "results.html",
        results=results,
        query=query,
        pages=pages,
        sort=sort_by,
        order=order,
        sort_fields=sort_fields,
        selected_sort=selected_sort,
        unavailable=unavailable,
    )


@store.route("/platforms", methods=['GET', 'POST'])
def platforms():
    if request.method == 'GET':
        return render_template("platform.html", platforms=db.get_platforms())

    platform_id = request.form.get('platform_id')

    if not platform_id:
        session['platform_id'] = None
    else:
        if db.get_platform(platform_id):
            session['platform_id'] = platform_id
        else:
            flash("Invalid platform.", "danger")

    session.permanent = True
    return redirect(url_for('.root'))


@store.route("/content/<content_type_id>")
def content(content_type_id):

    content_type = db.get_content_type_by_id(content_type_id)

    if not content_type:
        abort(404)

    category_id = request.args.get('category_id', type=int)
    sort_by = request.args.get('sort')
    order = request.args.get('order', type=int, default=-1)

    sort_order = "DESC" if order == -1 else "ASC"

    category = db.get_category(category_id)

    if category_id is not None and (not category or category['type_id'] != content_type['id']):
        flash("Invalid category.", "danger")
        return redirect(url_for('.content', content_type_id=content_type['id']))

    results, pages, out_of_range = helpers.paginate(lambda offset, limit: db.get_content(
        content_type_id=content_type['id'],
        category_id=category_id,
        platforms=[g.platform['id']] if g.platform else None,
        offset=offset,
        limit=limit,
        sort_by=sort_by,
        sort_order=sort_order
    ))

    if out_of_range:
        return out_of_range

    return render_template(
        "content.html",
        content_type=content_type,
        results=results,
        category=category,
        pages=pages,
        sort=sort_by,
        order=order,
        sort_fields=db.VALID_SORT_FIELDS,
    )


@store.route("/download")
def download():

    if not config['clients']:
        return redirect(url_for('.root'))

    results = db.get_items(config['clients'])

    content_type = db.get_content_type_by_id('apps')

    return render_template("download.html", content_type=content_type, results=results)


@store.route("/feed.xml")
def feed():

    rss = Element('rss', version="2.0")
    channel = SubElement(rss, 'channel')

    SubElement(channel, 'title').text = "Wunderland Store"
    SubElement(channel, 'description').text = "News, content and programs for retro devices."
    SubElement(channel, 'link').text = helpers.external_url_for('store.news_list')
    SubElement(channel, 'lastBuildDate').text = datetime.now(timezone.utc).strftime("%a, %d %b %Y %H:%M:%S GMT")

    news_items, total = db.get_news()
    for content in news_items:
        news_url = helpers.external_url_for('store.news', news_id=content['id'])

        item = SubElement(channel, 'item')
        SubElement(item, 'title').text = content['title']
        SubElement(item, 'link').text = news_url
        SubElement(item, 'description').text = ""
        SubElement(item, 'pubDate').text = content['date']
        SubElement(item, 'guid').text = news_url

    ET.indent(rss)

    xml = ET.tostring(rss, encoding='utf-8', xml_declaration=True, short_empty_elements=False)

    return Response(xml, mimetype='application/rss+xml')


SITEMAP_NS = "http://www.sitemaps.org/schemas/sitemap/0.9"


def _w3c_datetime(value):
    return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


@store.route("/sitemap.xml")
def sitemap():
    # Sessionless (see app.py), so g.platform isn't set: list everything, unfiltered.
    urlset = Element('urlset', xmlns=SITEMAP_NS)

    def add(endpoint, lastmod=None, **values):
        url = SubElement(urlset, 'url')
        SubElement(url, 'loc').text = helpers.canonical_url_for(endpoint, **values)
        if lastmod is not None:
            SubElement(url, 'lastmod').text = _w3c_datetime(lastmod)

    add('store.root')
    add('store.news_list')
    for endpoint in ('store.terms', 'store.privacy', 'store.copyright'):
        add(endpoint)

    categories = db.get_categories(only_with_content=True)
    # Every item has a category, so a type with no listed category has no visible items,
    # and its listing and browse pages would be empty.
    type_ids = {category['type_id'] for category in categories}

    for content_type in db.get_content_types():
        if content_type['id'] not in type_ids:
            continue
        add('store.content', content_type_id=content_type['id'])
        if content_type['show_categories']:
            add('store.browse_categories', content_type_id=content_type['id'])

    for category in categories:
        add('store.content', content_type_id=category['type_id'], category_id=category['id'])

    items, news_rows = db.get_sitemap_entries()

    for item in items:
        add('store.item', lastmod=item['updated_at'], content_id=item['id'])
        if item['has_screenshots']:
            add('store.images', lastmod=item['updated_at'], content_id=item['id'])

    for news_row in news_rows:
        add('store.news', lastmod=news_row['updated_at'], news_id=news_row['id'])

    ET.indent(urlset)

    xml = ET.tostring(urlset, encoding='utf-8', xml_declaration=True)

    return Response(xml, mimetype='application/xml')


# The legal pages (templates/legal/). Their contact details come from the legal section of the config.

@store.route("/terms")
def terms():
    return render_template("legal/terms.html")


@store.route("/privacy")
def privacy():
    return render_template("legal/privacy.html")


@store.route("/copyright")
def copyright():
    return render_template("legal/copyright.html")


@store.route("/news/<int:news_id>")
def news(news_id):

    news = db.get_one_news(news_id=news_id)

    if not news:
        abort(404)

    return render_template("news.html", news=news, title=news['title'], share=True)


@store.route("/")
def _root():

    return redirect(url_for('.root'), code=301)


@store.route("/home")
def root():

    # The newest content of every type, newest first; created_at is when an item was published.
    results, pages, out_of_range = helpers.paginate(lambda offset, limit: db.get_content(
        platforms=[g.platform['id']] if g.platform else None,
        offset=offset,
        limit=limit,
        sort_by='created_at',
        sort_order='DESC'
    ))

    if out_of_range:
        return out_of_range

    # Only the newest post, above the content; the rest are on the news list.
    news, _ = db.get_news(limit=1)

    return render_template("index.html", results=results, pages=pages, latest_news=news[0] if news else None)


@store.route("/news")
def news_list():

    news, pages, out_of_range = helpers.paginate(lambda offset, limit: db.get_news(offset=offset, limit=limit))

    if out_of_range:
        return out_of_range

    return render_template("news_list.html", news=news, pages=pages)
