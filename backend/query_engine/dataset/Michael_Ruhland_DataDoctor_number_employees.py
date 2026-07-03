# -*- coding: utf-8 -*-
"""
Created on Tue Nov 12 11:08:01 2024

@author: w82937
"""
import pandas as pd
import numpy as np
import DataDoctor

#########################
# 1. HILFSFUNKTIONEN
#########################

#########################
# 2. HAUPTFUNKTION 
#########################

#########################
# 3. SQL + KONFIGURATION
#########################
SQL_query = """
SELECT
    CAST(machine_id AS VARCHAR) AS machine_id,
    workshop,
    CAST(number_workers AS FLOAT) AS Neuer_Wert
from EX_Azure.application_access.masterdata_business_machine
"""

Databricks_query = """       
SELECT Material_MARC_MATNR AS Materialnummer,  
        Plant_MARC_WERKS AS Werk,  
        Task_List_Type_PLAS_PLNTY AS Plantyp,  
        Group_PLPO_PLNNR AS Plangruppe,  
        Group_Counter_PLAS_PLNAL AS Plangruppenzaehler,  
        Activity_PLPO_VORNR AS Vorgangsnummer,  
        CAST(Number_of_employees_PLPO_ANZMA AS FLOAT) AS Alter_Wert,  
        Object_ID_PLPO_ARBID AS Arbeitsplatz  
From dev_gold.GX_P.DataDoctor_number_employees
"""
#########################
# 4. MAIN
#########################
def main():
    #Projektinitialisierung
    DD_Anzma = DataDoctor.DD("number_employees", 1)
    DD_Anzma.sql_connection()
    DD_Anzma.Databricks_connection()

    #Daten laden
    SQL_table_machine = DD_Anzma.sql_getDataFrame(SQL_query)
    SAP_data = DD_Anzma.Databricks_getDataFrame(Databricks_query)
    #print("Länge SAP", len(SAP_data))
    #print(SAP_data.head())


    #Datensätze denen keine eindeutige nummer in SQL zugeordnet ist entfernen
    SQL_table_machine = SQL_table_machine[
        SQL_table_machine["Neuer_Wert"].notna()]

    SAP_data["Alter_Wert"] = SAP_data["Alter_Wert"].round(2)

    # Zusammenführen der Daten     
    merge = DD_Anzma.merge_data(SQL_table_machine, SAP_data, "machine_id", "Arbeitsplatz")
    #print("Länge nach dem merge", len(merge))
                
    # Fehlerprüfung
    res = DD_Anzma.find_errors(merge, "Alter_Wert", "Neuer_Wert", 0)
    #print("Länge Fehler", len(res))

    # Auswahl der relevanten Spalten und Fehlerausgabe
    res = res[["Plantyp", "Plangruppe", "Plangruppenzaehler",
                    "Vorgangsnummer", "Alter_Wert", "Neuer_Wert",
                    "Arbeitsplatz"]]  
    #Formatieren der Ausgabewerte
    res["Alter_Wert"] = res['Alter_Wert'].replace(0, np.nan).map(lambda x: f"{x:.2f}".replace('.', ',') if pd.notna(x) else '')
    res["Neuer_Wert"] = res['Neuer_Wert'].map(lambda x: f"{x:.2f}".replace('.', ','))

    #Ausgabe
    DD_Anzma.result(res)
    #DD_Anzma.create_excel(f"I:\I0463_BU_EX_P_Server\DataDoctor\Result_sheets\AnzmaKW.xlsx", res)
    DD_Anzma.sql_disconnect()
    DD_Anzma.Databricks_disconnect()
#########################
# 5. START
#########################
if __name__ == "__main__":
    main()




