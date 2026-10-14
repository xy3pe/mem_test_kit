#!/usr/bin/env python3
import os

from pymilvus import MilvusClient


client = MilvusClient(uri=os.environ["MEM2_MILVUS_URI"])
for name in (
    os.environ["MEM2_MILVUS_COLLECTION"],
    os.environ["MEM2_MILVUS_COLLECTION_L0"],
    os.environ["MEM2_MILVUS_COLLECTION_L1"],
):
    if client.has_collection(name):
        client.drop_collection(name)
