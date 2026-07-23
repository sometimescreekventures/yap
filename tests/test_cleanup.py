import yap


def test_leading_backchannels_stripped():
    assert yap.cleanup("Um, hello world.") == "hello world."
    assert yap.cleanup("Uh, um, so the deploy is done.") == "so the deploy is done."
    assert yap.cleanup("Mm-hmm. Right, sounds good.") == "Right, sounds good."
    assert yap.cleanup("uh-huh okay") == "okay"


def test_trailing_thanks_family_stripped():
    assert yap.cleanup("Um, hello world, thank you for watching.") == "hello world,"
    assert yap.cleanup("Done for today. Thanks so much!") == "Done for today."
    assert yap.cleanup("Wrapping up. Thank you very much for watching.") == "Wrapping up."
    assert yap.cleanup("See you then. Thanks for listening.") == "See you then."


def test_all_hallucination_becomes_empty():
    assert yap.cleanup("Thank you.") == ""
    assert yap.cleanup("Thanks for listening.") == ""
    assert yap.cleanup("uh-huh uh-huh") == ""
    assert yap.cleanup("Um.") == ""


def test_mid_utterance_thanks_preserved():
    text = "I want to thank you for the gift"
    assert yap.cleanup(text) == text


def test_normal_transcripts_unchanged():
    text = "The quick brown fox jumps over the lazy dog."
    assert yap.cleanup(text) == text


def test_word_boundaries_protect_real_words():
    # Regression: without \b anchors, "um"/"ah" matched word prefixes/suffixes.
    assert yap.cleanup("umbrella weather today") == "umbrella weather today"
    assert yap.cleanup("ahead of schedule") == "ahead of schedule"
    assert yap.cleanup("We visited Utah") == "We visited Utah"
    assert yap.cleanup("That was a blah") == "That was a blah"
    assert yap.cleanup("um umbrella") == "umbrella"


def test_casing_variants():
    assert yap.cleanup("UM HELLO") == "HELLO"
    assert yap.cleanup("AHA, got it. THANK YOU.") == "got it."


def test_whitespace_collapsed():
    assert yap.cleanup("  spaced   out   text  ") == "spaced out text"


def test_empty_input():
    assert yap.cleanup("") == ""
