ARG REDIS_IMAGE=redis:7.4-alpine
ARG ES_IMAGE=docker.elastic.co/elasticsearch/elasticsearch:8.15.3
ARG MILVUS_IMAGE=milvusdb/milvus:v2.4.13

FROM ${REDIS_IMAGE} AS redis
FROM ${ES_IMAGE} AS es
FROM ${MILVUS_IMAGE}

COPY --from=redis /lib/ /opt/bench-redis/lib/
COPY --from=redis /usr/lib/ /opt/bench-redis/usr-lib/
COPY --from=redis /usr/local/bin/redis-server /usr/local/bin/redis-cli /opt/bench-redis/bin/
COPY --from=es --chown=1000:0 /usr/share/elasticsearch/ /opt/bench-es/
COPY embedded-etcd.yml /milvus/configs/bench-etcd.yaml
COPY entrypoint.sh /usr/local/bin/bench-services
RUN chmod 0755 /usr/local/bin/bench-services && rm -rf /var/lib/milvus && ln -s /bench-data/milvus /var/lib/milvus
ENV ETCD_USE_EMBED=true ETCD_DATA_DIR=/var/lib/milvus/etcd ETCD_CONFIG_PATH=/milvus/configs/bench-etcd.yaml COMMON_STORAGETYPE=local
EXPOSE 6379 9200 19530
HEALTHCHECK --interval=5s --timeout=8s --start-period=90s --retries=3 CMD ["/usr/local/bin/bench-services","health"]
ENTRYPOINT ["/tini","--","/usr/local/bin/bench-services"]
CMD ["start"]
