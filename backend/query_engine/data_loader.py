import pandas as pd
from sqlalchemy import create_engine
from . import dataset
from . import tableinfos
from importlib import resources as impresources

def create_database():
  engine = create_engine(f"duckdb:///{impresources.files(dataset).joinpath("db.duckdb")}")
  load_data(engine)
  return engine

def load_data(engine):
  routings = pd.read_csv(impresources.files(dataset).joinpath("Michael_Ruhland_CA03_routings.csv"))
  bom = pd.read_csv(impresources.files(dataset).joinpath("Michael_Ruhland_CS03_bom.csv"))
  routings.to_sql("routings", engine, if_exists="replace")
  bom.to_sql("bom", engine, if_exists="replace")

def load_text_file(file_name):
    with impresources.files(tableinfos).joinpath(file_name).open("r") as f:
        return f.read()



