"""The charts of the HTML report can be read: axis labels and narrow screens."""

from __future__ import annotations

import re

import pytest

from procdiag.core import Diagnosis
from procdiag.report import ChartData, render_html

_GB = 1024**3


def _html(**series) -> str:
    return render_html(Diagnosis(findings=[], healthy=True), ChartData(**series))


def _charts(html: str) -> list[str]:
    return re.findall(r"<svg.*?</svg>", html, re.S)


def _axis_label(svg: str) -> str:
    """The y-axis maximum: the first right-aligned text of a chart."""
    return re.findall(r'text-anchor="end"[^>]*>([^<]*)<', svg)[0]


@pytest.mark.parametrize(
    ("used", "label"),
    [(10 * _GB, "11.0GB"), (200 * _GB, "220.0GB"), (300 * 1024**2, "330.0MB")],
)
def test_the_memory_axis_is_in_readable_units(used, label):
    html = _html(mem_used=[(0.0, float(used)), (60.0, used / 2)])
    (memory,) = [c for c in _charts(html) if "メモリ使用量" in c]

    assert _axis_label(memory) == label
    assert "(bytes)" not in memory


def test_an_axis_label_fits_left_of_the_plot():
    html = _html(
        cpu=[(0.0, 5.0), (60.0, 6.0)],
        mem_used=[(0.0, 930.0 * _GB), (60.0, 1.0 * _GB)],
        psi=[(0.0, 1.0, 2.0, 3.0), (60.0, 1.0, 2.0, 3.0)],
        mounts={"/": [(0.0, 50.0), (60.0, 51.0)]},
    )
    for chart in _charts(html):
        if "データなし" in chart:
            continue
        label = _axis_label(chart)
        end = float(re.search(r'<text x="(\d+)"[^>]*text-anchor="end"', chart)[1])
        assert len(label) * 6.2 <= end, label  # 6.2 px: a digit at font-size 10


def test_charts_shrink_to_a_narrow_screen():
    html = _html(
        cpu=[(0.0, 5.0), (60.0, 6.0)], psi=[(0.0, 1.0, 2.0, 3.0), (60.0, 1.0, 2.0, 3.0)]
    )
    charts = _charts(html)

    assert len(charts) >= 4
    for chart in charts:
        size = re.search(r'width="(\d+)" height="(\d+)"', chart)
        assert f'viewBox="0 0 {size[1]} {size[2]}"' in chart
    assert re.search(r"svg\s*{[^}]*max-width:\s*100%[^}]*height:\s*auto", html)
    assert '<meta name="viewport"' in html
