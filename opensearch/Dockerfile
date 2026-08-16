FROM opensearchproject/opensearch:latest

# This deployment serves BM25 text search over a single index (court-decisions).
# The stock image ships 26 plugins; only opensearch-security is actually used.
# The rest cost JVM metaspace (~83MB) and thread pools (~43 threads) at idle.
#
# Removal is dependents-first so each plugin-descriptor dependency check passes.
# opensearch-security and opensearch-system-templates are deliberately kept.
RUN for p in \
        opensearch-neural-search \
        opensearch-skills \
        opensearch-security-analytics \
        opensearch-knn \
        opensearch-ml \
        opensearch-alerting \
        opensearch-anomaly-detection \
        opensearch-geospatial \
        opensearch-index-management \
        opensearch-reports-scheduler \
        opensearch-search-relevance \
        opensearch-sql \
        opensearch-notifications \
        opensearch-notifications-core \
        opensearch-job-scheduler \
        opensearch-observability \
        opensearch-performance-analyzer \
        opensearch-asynchronous-search \
        opensearch-cross-cluster-replication \
        opensearch-custom-codecs \
        opensearch-flow-framework \
        opensearch-ltr \
        opensearch-ubi \
        query-insights \
    ; do \
        ./bin/opensearch-plugin remove "$p" || true; \
    done
