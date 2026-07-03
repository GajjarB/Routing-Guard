import logging
import os
import sys
from llama_index.core import SQLDatabase, SimpleDirectoryReader, Document
#from llama_index.readers.wikipedia import WikipediaReader
from llama_index.core.query_engine import NLSQLTableQueryEngine
from llama_index.core.indices.struct_store import SQLTableRetrieverQueryEngine
#from IPython.display import Markdown, display
from llama_index.core.callbacks import LlamaDebugHandler, CallbackManager
from llama_index.llms.ollama import Ollama
import asyncio


from sqlalchemy import (
    create_engine,
    MetaData,
    Table,
    Column,
    String,
    Integer,
    select,
    column,
)
from llama_index.core import SQLDatabase
from llama_index.llms.groq import Groq
from llama_index.llms.openrouter import OpenRouter
from llama_index.embeddings.huggingface import HuggingFaceEmbedding
from llama_index.core import Settings
from llama_index.core.indices.struct_store import SQLTableRetrieverQueryEngine
from llama_index.core.objects import (
    SQLTableNodeMapping,
    ObjectIndex,
    SQLTableSchema,
)
from llama_index.core import VectorStoreIndex
from backend.query_engine.data_loader import create_database
from backend.query_engine.data_loader import load_text_file
from backend.workflow.workflow import TextToSQLWorkflow1
from llama_index.core.prompts.default_prompts import DEFAULT_TEXT_TO_SQL_PROMPT
from llama_index.core import PromptTemplate
from llama_index.core.prompts.prompt_type import PromptType
from llama_index.core.retrievers import SQLRetriever
from pydantic import BaseModel, Field

class QueryEngine:
    def __init__(self, local=False, provider="groq"):
        self.llama_debug = LlamaDebugHandler()
        self.callback_manager = CallbackManager([self.llama_debug])
        # self.query_engine = self.create_engine(local=local, callback_manager=self.callback_manager)
        self.workflow = self.create_engine(local=local, provider=provider, callback_manager=self.callback_manager)
        # 1. Initialize the debug handler


    def create_engine(self, local=False, provider="groq", callback_manager=None):
      print("Creating query engine...")
      logging.basicConfig(stream=sys.stdout, level=logging.INFO)
      logging.getLogger().addHandler(logging.StreamHandler(stream=sys.stdout))

      if local:
        llm = Ollama(
          model="llama3.2:3b",
          request_timeout=360.0,
          # Manually set the context window to limit memory usage
          # context_window=20000,
          temperature=0.0,
          # system_prompt="You are a helpful assistant that can answer questions about routings and bom." \
          #   "Answer in One sentence.",
        )
      else:
        if provider == "groq":
          groq_api = os.getenv("GROQ_API")
          llm = Groq(api_key=groq_api, model="llama-3.3-70b-versatile",
              temperature=0.0,
              # system_prompt="You are a helpful assistant that can answer questions about routings and bom." \
              # "Answer in One sentence.",
              )
        else:
          openrouter_api = os.getenv("OPEN_ROUTER_API_KEY")
          llm = OpenRouter(
            api_key=openrouter_api,
            model="google/gemma-4-31b-it:free",
            temperature=0.0,
            # system_prompt="You are a helpful assistant that can answer questions about routings and bom." \
            #   "Answer in One sentence.",
            )

      Settings.embed_model = HuggingFaceEmbedding(model_name="BAAI/bge-base-en-v1.5", cache_folder="cache")
      Settings.llm = llm
      Settings.callback_manager = callback_manager
      engine = create_database()
      CUSTOM_TEXT_TO_SQL_TMPL = (
        "Given an input question, first create a syntactically correct {dialect} "
        "query to run, then look at the results of the query and return the answer. "
        "You can order the results by a relevant column to return the most "
        "interesting examples in the database.\n\n"
        "Never query for all the columns from a specific table, only ask for a "
        "few relevant columns given the question.\n\n"
        "Pay attention to use only the column names that you can see in the schema "
        "description. "
        "Be careful to not query for columns that do not exist. "
        "Pay attention to which column is in which table. "
        "Also, qualify column names with the table name when needed. \n"
        "Previous SQL error: {sql_error}\n\n"
        "You are required to use the following format, each taking one line:\n\n"
        "Question: Question here\n"
        "SQLQuery: SQL Query to run\n"
        "SQLResult: Result of the SQLQuery\n"
        "Answer: Final answer here\n\n"
        "Only use tables listed below.\n"
        "{schema}\n\n"
        "Question: {query_str}\n"
        "SQLQuery: "
      )

      CUSTOM_TEXT_TO_SQL_PROMPT = PromptTemplate(
          CUSTOM_TEXT_TO_SQL_TMPL,
          prompt_type=PromptType.TEXT_TO_SQL,
      )
      text2sql_prompt = CUSTOM_TEXT_TO_SQL_PROMPT.partial_format(
          dialect=engine.dialect.name
      )
      # text2sql_prompt = DEFAULT_TEXT_TO_SQL_PROMPT.partial_format(
      #     dialect=engine.dialect.name
      # )

      all_table_names = ["routings", "bom"]
      # all_table_names = {"routings": "A table containing routing information."
      #                    "It contain information from four core routing tables, one work center table and one quality table."
      #                    "It contain information from the PLKO table which is the Routing Header it contains routing header information"
      #                    "It contain information from the MAPL table which Links materials to their routings."
      #                    "It contain information from the PLPO table which is the Routing Operations it contains the operations for each routing"
      #                    "It contains the following fields:"
      #                    "- Material_MAPL_MATNR — Material number"
      #                    "- Group_Counter_MAPL_PLNAL — Routing group and group counter"
      #                    "- Task_List_Type_MAPL_PLNTY — Task list type (N=routing, R=rate routing, S=reference operation set, etc.)"
      #                    "- Plant_MAPL_WERKS — Plant"
      #                    "- Valid_From_MAPL_DATUV — Valid from"
      #                    "- Supplier_MAPL_LIFNR — Supplier (for subcontracting or sales routings)"
      #                    "- Sales_document_MAPL_VBELN — Sales document"
      #                    "- WBS_Element_MAPL_PSPNR — WBS element (for project manufacturing)"
      #                    "- Routing_Version_MAPL_VERSN — Routing version"
      #                    "- Group_PLKO_PLNNR — Routing group"
      #                    "- Group_Counter_PLKO_PLNAL — Routing group counter"
      #                    "- Task_List_Type_PLKO_PLNTY — Task list type"
      #                     "- Usage_PLKO_VERWE — Usage (production, plant maintenance, etc.)"
      #                     "- Overall_Status_PLKO_STATU — Overall status"
      #                     "- Task_List_Unit_PLKO_PLNME — Task list unit"
      #                     "- Lot_Size_Range_PLKO_LOSVN and PLKO_LOSBS — Lot"
      #                     "- Size_Range_PLKO_LOSVN and PLKO_LOSBS — Lot size range"
      #                     "- Planner_Group_PLKO_VAGRP — Planner group"
      #                     "- Description_PLKO_KTEXT — Description"
      #                     "- Maintenance_Strategy_PLKO_STRAT — Maintenance strategy (PM routings)"
      #                     "- Planning_Plant_PLKO_IWERK and PLKO_ISTRU — Planning plant and assembly"
      #                     "- Linked_BOM_PLKO_STLNR, PLKO_STLAL, and PLKO_STLTY — Linked BOM (routing can reference a BOM)"
      #                     "- Controlling_Area_PLKO_KOKRS — Controlling area"
      #                     "- Base_Quantity_PLKO_BMSCH, PLKO_MEINH, PLKO_UMREZ, and PLKO_UMREN — Base quantity, unit, and conversion"
      #                     "- Routing_Version_PLKO_VERSN — Routing version"
      #                     "- Activity_PLPO_VORNR — Operation/activity number (e.g. 0010, 0020)"
      #                     "- Control_key_PLPO_STEUS — Control key (determines if op is internal, external, milestone, etc.)"
      #                     "- Plng_Work_Center_Grp_PLKO_ARBID — Work center object ID"
      #                     "- Plant_PLPO_WERKS — Plant"
      #                     "- Operation_short_text_PLPO_LTXA1 — Operation short text"
      #                     "- Description_PLPO_LTXA2 — Operation description"

      #                    ,
      #                    "bom": "A table containing bill of materials information."
      #                    }

      sql_database = SQLDatabase(engine)
      sql_retriever = SQLRetriever(sql_database)
      table_node_mapping = SQLTableNodeMapping(sql_database)

      table_schema_objs = []
      for table_name in all_table_names:
          context_str = load_text_file(f"{table_name}.description")
          table_schema_objs.append(SQLTableSchema(table_name=table_name, context_str=context_str))

      obj_index = ObjectIndex.from_objects(
          table_schema_objs,
          table_node_mapping,
          VectorStoreIndex,
      )
      obj_retriever = obj_index.as_retriever(similarity_top_k=1)
      # query_engine = SQLTableRetrieverQueryEngine(
      #     sql_database,
      #     obj_index.as_retriever(similarity_top_k=1),
      #     llm=llm,
      # )
      # return query_engine
      response_synthesis_prompt_str = (
          "Given an input question, synthesize a response from the query results.\n"
          "Query: {query_str}\n"
          "SQL: {sql_query}\n"
          "SQL Response: {context_str}\n"
          "Response: "
      )
      response_synthesis_prompt = PromptTemplate(
          response_synthesis_prompt_str,
      )
      workflow = TextToSQLWorkflow1(
        obj_retriever,
        text2sql_prompt,
        sql_retriever,
        response_synthesis_prompt,
        sql_database,
        llm,
        verbose=False,
        timeout=360.0,
      )
      return workflow

    async def query(self, query_text):
        # response = self.query_engine.query(query_text)
        # for event_pair in self.llama_debug.get_event_pairs():
        #   print("Prompt/Input:", event_pair.start_event)
        #   print("Response/Output:", event_pair.end_event)
        response = await self.workflow.run(
          query=query_text
        )
        return response






