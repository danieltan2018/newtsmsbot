# TSMS Bot (v2.0)

A serverless Telegram bot for church members to search for song lyrics, musical scores and audio recordings across a catalog of over 3,700 songs and several hymnbooks.

## Key Capabilities

- **Search & Lookups**: Instant search by songbook number or fuzzy lyric matching across editions.
- **Worship Media**: On-demand delivery of sheet music scores, piano/choral MP3s, chords, and choir video links.
- **PowerPoint Generation**: Generates projection-ready `.pptx` lyric slides on the fly.
- **AI Song Explanations**: Devotional insights and theological context powered by Google Gemini.
- **Communities**: Opt-in co-worship groups offered when users look up the same song together, featuring song broadcasting, invitation windows, and auto-rollover.

## Architecture & Stack

- **Compute**: AWS Lambda running Python 3.14 on `arm64`, exposed via Lambda Function URLs with asynchronous self-invocation for Telegram webhooks.
- **Storage**: AWS DynamoDB for user state, live Community sessions, search recents, and audit logs.
- **Monitoring**: CloudWatch alarms with an isolated notification Lambda, retry backoff, and an encrypted dead-letter queue.
- **CI/CD**: Pull requests targeting `main` run build, tests and catalog sanity checks without AWS access. A separate GitHub Actions workflow uses AWS OIDC authentication to deploy to staging on push to `main` and to production only by manual dispatch.
- **Testing**: Comprehensive automated suite (`pytest tests`) with mocked AWS and Telegram services.

## Manual CA, SGM and Getty refresh safety

Each source catalog includes one official song-page URL per record, displayed alongside the song actions. Regenerate all three source catalogs and their paired media files once when upgrading from older direct resource links; cache generation rejects incomplete or legacy links. Getty’s default refresh writes the book and media/g_links.txt together; an alternate --output path writes a book-only preview.

Run only one refresh at a time from the repository root, with catalog generation stopped. Each scraper's two output files are validated and staged before replacement; ordinary replacement or directory-sync errors trigger compensating rollback. This is not a cross-file atomic transaction: a crash or concurrent reader can still observe a mixed pair. If the scraper reports an unresolved hidden staging directory beside either output, inspect the `previous` and `candidate` files and restore/verify **both** outputs as one matching pair before removing the recovery directories or generating the catalog. Do not delete backups or assume the visible files are matched solely because both exist.
