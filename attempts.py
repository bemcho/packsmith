"""Where a card's draft attempts are recorded, shared by the source and draft steps."""


def card_stem(card_id):
    return card_id.replace(":", "_").replace("/", "_")


def attempt_file(drafts, card_id, number):
    return drafts / f"{card_stem(card_id)}.{number}.attempt.json"


def next_attempt_number(drafts, card_id):
    number = 1
    while attempt_file(drafts, card_id, number).exists():
        number += 1
    return number


def first_attempt_recorded(drafts, card_id):
    return attempt_file(drafts, card_id, 1).exists()
