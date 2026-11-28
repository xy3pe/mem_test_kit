FROM redis:7.4-alpine@sha256:7f7d30b7fdd09467bac58198a1f166dd69789d348d4fe859cccb20e0cf287fbe AS redis
FROM docker.elastic.co/elasticsearch/elasticsearch:8.15.3@sha256:01c1732062b4a846c5ca687b0094b89bad0bfed00c6d71626db32fb8f3131a78 AS es
FROM milvusdb/milvus:v2.4.13@sha256:c02f0793c765bbb8d29f072581379a4ad85899e464996e6ccd563e03ac1d207a
COPY --from=redis /lib/ /opt/bench-redis/lib/
COPY --from=redis /usr/lib/ /opt/bench-redis/usr-lib/
COPY --from=redis /usr/local/bin/redis-server /usr/local/bin/redis-cli /opt/bench-redis/bin/
COPY --from=es --chown=1000:0 /usr/share/elasticsearch/ /opt/bench-es/
COPY embedded-etcd.yml /milvus/configs/bench-etcd.yaml
COPY entrypoint.sh /usr/local/bin/bench-services
RUN chmod 0755 /usr/local/bin/bench-services && ln -s /bench-data/milvus /var/lib/milvus
ENV ETCD_USE_EMBED=true ETCD_DATA_DIR=/var/lib/milvus/etcd ETCD_CONFIG_PATH=/milvus/configs/bench-etcd.yaml COMMON_STORAGETYPE=local
EXPOSE 6379 9200 19530
HEALTHCHECK --interval=10s --timeout=8s --start-period=90s --retries=3 CMD ["/usr/local/bin/bench-services","health"]
ENTRYPOINT ["/tini","--","/usr/local/bin/bench-services"]
CMD ["start"]
