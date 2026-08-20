"""Official Python SDK for letter.app.

Example:
    from letterapp import Letter

    letter = Letter(api_key=os.environ["LETTER_API_KEY"])
    letter.identify(user_id="user_123", email="alice@example.com")
    letter.track(user_id="user_123", event="Signed Up")
    letter.send(
        to="alice@example.com",
        subject="Reset your password",
        html="<p>Click <a href='https://...'>here</a>.</p>",
    )
    letter.close()
"""

from .client import Letter, LetterError, __version__

__all__ = ["Letter", "LetterError", "__version__"]
