from datetime import datetime
from typing import List

from typing_extensions import NotRequired, TypedDict


MISSING_RSS_SUMMARY = "No summary provided by the RSS feed."


class Story(TypedDict):
    domain: str
    headline: str
    summary: str
    reason: str
    source_url: NotRequired[str]


class StoryCandidate(TypedDict):
    id: str
    headline: str
    summary: str
    source: str
    published_at: datetime | None


class NewsworthinessDecision(TypedDict):
    selected_story_id: str | None
    reason: str


class RankedStory(TypedDict):
    rank: int
    story: Story
    editorial_reason: str


class EditorialPackage(TypedDict):
    instagram_story_contents: List["InstagramStoryContent"]
    instagram_publication: "PublicationResult"
    x_content: "XContent"
    x_publication: "PublicationResult"


class InstagramContent(TypedDict):
    caption: str


class InstagramStoryContent(RankedStory):
    instagram_content: InstagramContent
    image_prompt: "ImagePrompt"
    generated_image: "GeneratedImage"
    stored_image: "StoredImage"


class XContent(TypedDict):
    post: str


class ImagePrompt(TypedDict):
    image_prompt: str


class GeneratedImage(TypedDict):
    file_path: str


class StoredImage(TypedDict):
    object_key: str
    public_url: str


class PublicationRequest(TypedDict):
    caption: NotRequired[str]
    image_url: NotRequired[str]
    image_urls: NotRequired[List[str]]
    image_paths: NotRequired[List[str]]
    text: NotRequired[str]


class PublicationResult(TypedDict):
    platform: str
    publication_id: str
    publication_url: str
    status: NotRequired[str]
    error: NotRequired[str]


class EditorialState(TypedDict, total=False):
    stories: List[Story]
    ranked_stories: List[RankedStory]
    instagram_story_contents: List[InstagramStoryContent]
    instagram_publication: PublicationResult
    x_content: XContent
    x_publication: PublicationResult
