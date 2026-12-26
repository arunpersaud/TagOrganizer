"""What the timeline is given: the dates of the photos the filter shows."""

from datetime import datetime

from sqlmodel import Session

from tagorganizer import db
from tagorganizer.models import Item, ItemTagLink, Tag
from tagorganizer.widgets.tag_bar import Filters


def test_only_the_filtered_dated_items_are_returned(temp_db):
    with Session(temp_db) as session:
        beach = Tag(name="beach")
        session.add(beach)
        session.flush()
        tagged = Item(uri="/a.jpg", date=datetime(2020, 1, 1))
        other = Item(uri="/b.jpg", date=datetime(2021, 1, 1))
        undated = Item(uri="/c.jpg")
        session.add_all([tagged, other, undated])
        session.flush()
        session.add(ItemTagLink(item_id=tagged.id, tag_id=beach.id))
        session.add(ItemTagLink(item_id=undated.id, tag_id=beach.id))
        session.commit()

    assert sorted(db.get_dates()) == [datetime(2020, 1, 1), datetime(2021, 1, 1)]
    assert db.get_dates(Filters(tags=["beach"])) == [datetime(2020, 1, 1)]


def test_the_histogram_takes_the_dates_in_one_conversion(qapp):
    from tagorganizer.widgets.timeline import Timeline

    class _Main:
        pass

    dates = [datetime(2020, 1, d) for d in range(1, 29)]
    timeline = Timeline(_Main())
    timeline.plot_histogram(dates)
    assert len(timeline.dates_plt) == len(dates)
    assert timeline.dates_plt.min() < timeline.dates_plt.max()
