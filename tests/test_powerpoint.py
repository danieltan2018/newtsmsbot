"""PowerPoint export preserves stanza order using synthetic song fixtures."""
import pytest
from pptx import Presentation

import lambda_function as lf


@pytest.mark.parametrize("label", ["Chorus:", "Refrain:"])
@pytest.mark.parametrize("with_later_verses", [False, True])
def test_repeated_chorus_slide_order(monkeypatch, label, with_later_verses):
    refrain = f"{label}\nSample repeat line"
    stanzas = ["First example stanza", refrain]
    if with_later_verses:
        stanzas.extend(["Second example stanza", "Third example stanza"])
    expected = ["First example stanza", refrain]
    if with_later_verses:
        expected.extend(["Second example stanza", refrain, "Third example stanza", refrain])
    monkeypatch.setattr(lf, "SONGS", {"TSMS 1": "\n\n".join(["TSMS 1 Sample title", *stanzas])})
    monkeypatch.setattr(lf, "TITLES", {"TSMS 1": "Sample title"})

    deck = Presentation(lf.make_ppt("TSMS 1"))
    assert len(deck.slides) == len(expected) + 1
    assert deck.slides[0].shapes[0].text.strip() == "Sample title\v(TSMS 1)"
    for index, stanza in enumerate(expected, 1):
        slide = deck.slides[index]
        assert slide.shapes[0].text.strip() == f"{index}/{len(expected)}"
        assert slide.shapes[1].text.strip().replace("\v", "\n") == stanza


def test_no_chorus_preserves_stanzas(monkeypatch):
    stanzas = ["Example first line\nExample second line", "Another example stanza"]
    monkeypatch.setattr(lf, "SONGS", {"TSMS 1": "\n\n".join(["TSMS 1 Sample title", *stanzas])})
    monkeypatch.setattr(lf, "TITLES", {"TSMS 1": "Sample title"})

    deck = Presentation(lf.make_ppt("TSMS 1"))
    assert len(deck.slides) == 3
    assert [slide.shapes[1].text.strip().replace("\v", "\n") for slide in list(deck.slides)[1:]] == stanzas
