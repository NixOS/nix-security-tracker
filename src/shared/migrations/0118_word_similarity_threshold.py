from django.db import migrations

# Postgres defaults to 0.6, which misses single-letter typos in short names
# (e.g. "reqests" vs "requests" scores 0.55).
# Package search relies on this for its `%>` matches.
WORD_SIMILARITY_THRESHOLD = 0.5

# ALTER DATABASE only affects connections opened afterwards,
# so also SET it on the migrating connection (e.g. the one tests reuse).
SET_THRESHOLD = f"""
DO $$
BEGIN
    EXECUTE format(
        'ALTER DATABASE %I SET pg_trgm.word_similarity_threshold = {WORD_SIMILARITY_THRESHOLD}',
        current_database()
    );
END
$$;
SET pg_trgm.word_similarity_threshold = {WORD_SIMILARITY_THRESHOLD};
"""

RESET_THRESHOLD = """
DO $$
BEGIN
    EXECUTE format(
        'ALTER DATABASE %I RESET pg_trgm.word_similarity_threshold',
        current_database()
    );
END
$$;
RESET pg_trgm.word_similarity_threshold;
"""


class Migration(migrations.Migration):
    dependencies = [
        ("shared", "0117_package_trigram_indexes"),
    ]

    operations = [
        migrations.RunSQL(SET_THRESHOLD, reverse_sql=RESET_THRESHOLD),
    ]
