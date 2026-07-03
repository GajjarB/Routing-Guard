from duckdb import sql
import re
from llama_index.core.workflow import (
    Workflow,
    StartEvent,
    StopEvent,
    step,
    Context,
    Event,
)

from llama_index.core.prompts.default_prompts import DEFAULT_TEXT_TO_SQL_PROMPT
from llama_index.core import PromptTemplate
from llama_index.core.llms import ChatResponse
from llama_index.core.objects import (
    SQLTableNodeMapping,
    ObjectIndex,
    SQLTableSchema,
)
from sqlalchemy import sql
from typing import List
from workflows.retry_policy import (
    retry_policy,
    stop_after_attempt,
    wait_fixed,
)
from workflows import catch_error
from workflows.events import StepFailedEvent
import asyncio

class NotAllowedError(Exception):
    """Custom exception for disallowed SQL statements."""
    pass

def parse_response_to_sql(chat_response: ChatResponse) -> str:
    """Parse response to SQL."""
    print(f"> Parsing chat response to SQL. Original response: {chat_response}")
    response = chat_response.message.content
    sql_query_start = response.find("SQLQuery:")
    if sql_query_start != -1:
        response = response[sql_query_start:]
        # TODO: move to removeprefix after Python 3.9+
        if response.startswith("SQLQuery:"):
            response = response[len("SQLQuery:") :]
    sql_result_start = response.find("SQLResult:")
    if sql_result_start != -1:
        response = response[:sql_result_start]
    response = response.strip().strip("```").strip();
    response = re.sub('sql', '', response, flags=re.IGNORECASE).strip()
    return response



def get_table_context_str(table_schema_objs: List[SQLTableSchema], sql_database):
    """Get table context string."""
    context_strs = []
    for table_schema_obj in table_schema_objs:
        table_info = sql_database.get_single_table_info(
            table_schema_obj.table_name
        )
        if table_schema_obj.context_str:
            table_opt_context = " The table description is: "
            table_opt_context += table_schema_obj.context_str
            table_info += table_opt_context

        context_strs.append(table_info)
    return "\n\n".join(context_strs)

class TableRetrieveEvent(Event):
    """Result of running table retrieval."""

    table_context_str: str
    query: str


class TextToSQLEvent(Event):
    """Text-to-SQL event."""

    sql: str
    query: str

class MyStopEvent(StopEvent):
    """Custom StopEvent to handle errors in a specific way."""
    
    result: str
    sql: str = ""  # Optional field to include the SQL that caused the error, if relevant

class RetryEvent(Event):
    """Event to trigger a retry of the SQL generation step after a failure."""

    sql: str
    query: str
    exception: Exception
    table_context_str: str


class TextToSQLWorkflow1(Workflow):
    """Text-to-SQL Workflow that does query-time table retrieval."""

    def __init__(
        self,
        obj_retriever,
        text2sql_prompt,
        sql_retriever,
        response_synthesis_prompt,
        sql_database,
        llm,
        *args,
        **kwargs,
    ) -> None:
        """Init params."""
        super().__init__(*args, **kwargs)
        self.obj_retriever = obj_retriever
        self.text2sql_prompt = text2sql_prompt
        self.sql_retriever = sql_retriever
        self.response_synthesis_prompt = response_synthesis_prompt
        self.sql_database = sql_database
        self.llm = llm

    @step
    async def retrieve_tables(
        self, ctx: Context, ev: StartEvent
    ) -> TableRetrieveEvent:
        await ctx.store.set("query", ev.query)
        """Retrieve tables."""
        print(f"> Retrieving tables for query: {ev.query}")
        table_schema_objs = self.obj_retriever.retrieve(ev.query)
        print(f"> Retrieved tables: {len(table_schema_objs)}")
        table_context_str = get_table_context_str(table_schema_objs, self.sql_database)
        print(f"> Table context string: {table_context_str}")
        await ctx.store.set("table_context_str", table_context_str)
        return TableRetrieveEvent(
            table_context_str=table_context_str, query=ev.query
        )

    @step
    async def retry_sql(self, ctx: Context, ev: RetryEvent) -> TableRetrieveEvent:
        """Step to trigger retry of SQL generation after a failure."""
        print(f"> Retrying SQL generation after error: {ev.exception}")
        await ctx.store.set("sql_error", str(ev.exception))
        return TableRetrieveEvent(
            table_context_str=ev.table_context_str,
            query=ev.query,
        )

    @step
    async def generate_sql(
        self, ctx: Context, ev: TableRetrieveEvent
    ) -> TextToSQLEvent | MyStopEvent:
        """Generate SQL statement."""
        print(f"> Generating SQL for query: {ev.query}")
        fmt_messages = self.text2sql_prompt.format_messages(
            query_str=ev.query, schema=ev.table_context_str
        )
        print(f"> Text2SQL prompt messages: {fmt_messages}")
        sql_error = await ctx.store.get("sql_error", None)
        if sql_error:
            fmt_messages = self.text2sql_prompt.format_messages(
                query_str=ev.query, schema=ev.table_context_str, sql_error=sql_error
            )
        print(f"> Final Text2SQL prompt messages: {fmt_messages}")
        chat_response = self.llm.chat(fmt_messages)
        print(f"> Generate SQL Chat response: {chat_response}")
        
        sql = parse_response_to_sql(chat_response)
        if not "select" in sql.lower():
          return MyStopEvent(result=f"error: Data Manipulation Statement not allowed in this version.", sql=sql)
        print(f"> Parsed SQL: {sql}")
        return TextToSQLEvent(sql=sql, query=ev.query, table_context_str=ev.table_context_str)

    @step(
        retry_policy=retry_policy(
            wait=wait_fixed(5),
            stop=stop_after_attempt(3),
        )
    )
    def generate_response(self, ctx: Context, ev: TextToSQLEvent) -> MyStopEvent:
        """Run SQL retrieval and generate response."""
        retrieved_rows = self.sql_retriever.retrieve(ev.sql)
        fmt_messages = self.response_synthesis_prompt.format_messages(
            sql_query=ev.sql,
            context_str=str(retrieved_rows),
            query_str=ev.query,
        )
        chat_response = self.llm.chat(fmt_messages)
        return MyStopEvent(result=chat_response, sql=ev.sql)

    @catch_error(for_steps=["generate_response"])
    async def on_sql_error(
        self, ctx: Context, ev: StepFailedEvent
    ) -> MyStopEvent | RetryEvent:
        print(f"> Caught error {ev}")
        if type(ev.input_event) == TextToSQLEvent and type(ev.exception) != NotAllowedError:
          return RetryEvent(sql=ev.input_event.sql, query=ev.input_event.query, exception=ev.exception,
                             table_context_str=ev.input_event.table_context_str)
            # return TableRetrieveEvent(
            #     table_context_str=table_context_str, query=query
            # )
        else:
          return MyStopEvent(result=f"error: {ev.exception}")
        # print(f"> Caught error {ev}")
        # print(f"> context: {ctx}")
        # if type(ev.exception) == NotImplementedError:
        #     await ctx.store.set("sql_error", str(ev.exception))
        #     query = await ctx.store.get("query", "")
        #     table_context_str = await ctx.store.get("table_context_str", "")
        #     # return TableRetrieveEvent(
        #     #     table_context_str=table_context_str, query=query
        #     # )
        #     return StopEvent(result=f"error: {ev.exception}")
        # else:
        #     return StopEvent(result=f"error: {ev.exception}")


def get_table_context_and_rows_str(
    query_str: str,
    table_schema_objs: List[SQLTableSchema],
    verbose: bool = False,
    sql_database = None,
):
    """Get table context string."""
    context_strs = []
    for table_schema_obj in table_schema_objs:
        # first append table info + additional context
        table_info = sql_database.get_single_table_info(
            table_schema_obj.table_name
        )
        if table_schema_obj.context_str:
            table_opt_context = " The table description is: "
            table_opt_context += table_schema_obj.context_str
            table_info += table_opt_context

        # also lookup vector index to return relevant table rows
        vector_retriever = vector_index_dict[
            table_schema_obj.table_name
        ].as_retriever(similarity_top_k=2)
        relevant_nodes = vector_retriever.retrieve(query_str)
        if len(relevant_nodes) > 0:
            table_row_context = "\nHere are some relevant example rows (values in the same order as columns above)\n"
            for node in relevant_nodes:
                table_row_context += str(node.get_content()) + "\n"
            table_info += table_row_context

        if verbose:
            print(f"> Table Info: {table_info}")

        context_strs.append(table_info)
    return "\n\n".join(context_strs)

class TextToSQLWorkflow2(TextToSQLWorkflow1):
    """Text-to-SQL Workflow that does query-time row AND table retrieval."""

    @step
    def retrieve_tables(
        self, ctx: Context, ev: StartEvent
    ) -> TableRetrieveEvent:
        """Retrieve tables."""
        table_schema_objs = self.obj_retriever.retrieve(ev.query)
        table_context_str = get_table_context_and_rows_str(
            ev.query, table_schema_objs, verbose=self._verbose
        )
        return TableRetrieveEvent(
            table_context_str=table_context_str, query=ev.query
        )