"""Small real-GDAL grouped workflow; NASA transport is a recorded synthetic fixture."""
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock
try:
    from osgeo import gdal, osr
    import numpy as np
except ImportError:
    gdal=None


@unittest.skipIf(gdal is None,'Run with configured GDAL Python')
class GroupedRasterTests(unittest.TestCase):
    def test_empty_singleton_keeps_zero_count_and_world_file_on_resume(self):
        from swotflow.processing import mosaic
        from tests.test_lite_grouping import name
        gdal.UseExceptions()
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            source = root / Path(name('UTM35L')).with_suffix('.tif')
            ds = gdal.GetDriverByName('GTiff').Create(str(source), 2, 2, 2, gdal.GDT_Float32)
            ds.SetGeoTransform((500050,100,0,900050,0,-100))
            for idx in (1, 2):
                band = ds.GetRasterBand(idx)
                band.SetNoDataValue(-9999)
                band.Fill(-9999)
            ds = band = None
            config = mosaic.MosaicConfig(root, root/'out', manifest_csv=root/'logs'/'mosaic_manifest.csv',
                                         verified_workflow=True)
            group, = mosaic.build_mosaic_plan(config).groups
            mosaic.copy_singleton(group, config)
            self.assertTrue(group.output_file.name.endswith('_n0.tif'))
            self.assertTrue(group.output_file.with_suffix('.tfw').exists())
            rebuilt, = mosaic.build_mosaic_plan(config).groups
            self.assertEqual(rebuilt.output_file, group.output_file)
            self.assertEqual(gdal.Open(str(group.output_file)).GetMetadataItem('SWOTFLOW_VALID_SOURCE_COUNT'), '0')

    def test_nonempty_source_count_uses_paired_candidates_before_overlap(self):
        from swotflow.processing.mosaic import rewrite_quality_band
        gdal.UseExceptions()
        def raster():
            ds = gdal.GetDriverByName('MEM').Create('', 1024, 2, 2, gdal.GDT_Float32)
            for index in (1, 2):
                band = ds.GetRasterBand(index)
                band.SetNoDataValue(-9999)
                band.Fill(-9999)
            return ds
        empty, winner, loser, masked = (raster() for _ in range(4))
        for ds, value, qa in ((empty, 17, 255), (winner, 20, 1), (loser, 21, 3), (masked, 22, 0)):
            for index, v in ((1,value), (2,qa)):
                ds.GetRasterBand(index).WriteArray(np.array([[v]], np.float32), 1023, 1)
        masked.GetRasterBand(1).CreateMaskBand(0)
        masked.GetRasterBand(1).GetMaskBand().Fill(0)
        out = raster()
        self.assertEqual(rewrite_quality_band(out, [empty, winner, loser, masked], -9999, -9999), 2)
        self.assertEqual(out.GetMetadataItem('SWOTFLOW_VALID_SOURCE_COUNT'), '2')
        self.assertEqual(out.GetRasterBand(1).ReadAsArray()[1,1023], 20)
        self.assertEqual(rewrite_quality_band(out, [empty], -9999, -9999), 0)
        self.assertEqual(out.GetMetadataItem('SWOTFLOW_VALID_SOURCE_COUNT'), '0')

    def test_north_south_paired_pixels_interruption_resume_and_cleanup(self):
        from swotflow_lite import project as model, grouped_runner as grouped, grouping as g
        from swotflow.processing import automation as engine
        from swotflow.processing.download import normalize_granule
        from swotflow.catalog.history import CatalogHistory, product_record
        from swotflow.verification.download import verified_file
        from swotflow.verification.pipeline import VerificationStore, expected_checksum
        from swotflow.verification.source import check_sources
        from tests.test_download_tool import FakeGranule
        from tests.test_lite_grouping import name
        gdal.UseExceptions()
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp)
            for tiles,epsg,token in [(['UTM36N','UTM36P'],32636,'UTM36N'),(['UTM36L','UTM36M'],32736,'UTM36S')]:
                with self.subTest(hemisphere=token):
                    with mock.patch.object(model,'defaults_path',return_value=root/'none.json'):
                        project=model.create(root/token,token)
                    c=project.config;c['gdal']['python']=sys.executable
                    c['download'].update(utm_tiles=tiles,start_date='2023-09-20',end_date='2023-09-20')
                    c['extract']['workers']=1;c['mosaic'].update(workers=1,grouping_mode=g.HEMISPHERE)
                    c['lite'].update(cleanup_intermediates=False,min_free_gib=0.001)
                    logs=project.root/'00_logs';raw=project.root/'01_downloads'
                    # Use the real project path mapping, not a separate test pipeline.
                    raw=Path(c['processing']['raw_downloads']);raw.mkdir(parents=True,exist_ok=True)
                    history=CatalogHistory(logs/'nasa_catalog_history.sqlite3')
                    scan=history.begin({'tiles':tiles,'start':'2023-09-20','end':'2023-09-20',
                        'acquisition_start_date':'2023-09-20','acquisition_end_date':'2023-09-20'})
                    candidates=[];granules=[]
                    # Third granule belongs to a selected tile but contains only fill.
                    for index,tile in enumerate([*tiles, tiles[1]]):
                        filename=name(tile,scene=f'{index+1:03d}F');path=raw/filename
                        mem=gdal.GetDriverByName('MEM').Create('',8,6,2,gdal.GDT_Float32)
                        crs=osr.SpatialReference();crs.ImportFromEPSG(epsg)
                        mem.SetProjection(crs.ExportToWkt());mem.SetGeoTransform((500050+index*400,100,0,900050,0,-100))
                        for bandno,var,value in ((1,'wse',100+100*index),(2,'wse_qual',2-index)):
                            band=mem.GetRasterBand(bandno);band.SetMetadataItem('NETCDF_VARNAME',var)
                            fill=-9999 if bandno==1 else 255
                            band.SetNoDataValue(fill);band.Fill(fill if index == 2 else value)
                            band.WriteArray(np.array([[fill]],np.float32),0,0)
                        nc=gdal.GetDriverByName('netCDF').CreateCopy(str(path),mem,options=['FORMAT=NC4'])
                        nc=mem=band=None
                        ds=gdal.OpenEx(str(path),gdal.OF_MULTIDIM_RASTER|gdal.OF_UPDATE)
                        group=ds.GetRootGroup()
                        for var,b in [('wse',1),('wse_qual',2)]:
                            arr=group.OpenMDArray(var+str(b));arr.Rename(var);arr=None
                        ds=group=None
                        fake=FakeGranule(filename,concept_id=str(index))
                        fake['umm']['DataGranule']={'ArchiveAndDistributionInformation':[{'Name':filename,'SizeInBytes':path.stat().st_size,
                            'Checksum':{'Algorithm':'MD5','Value':hashlib.md5(path.read_bytes()).hexdigest()}}]}
                        granule=normalize_granule(fake);granules.append(granule)
                        self.assertTrue(verified_file(path,granule,logs))
                        candidates.append(product_record(fake,'synthetic-originals'))
                    history.page(scan,'synthetic',1,{}, {'hits':len(candidates)},candidates);history.finish(scan,granules,'complete')
                    batch={'id':token,'tile':token,'tiles':tiles,'grouping_mode':g.HEMISPHERE,
                        'start':'2023-09-20','end':'2023-09-20','expected':{x['filename']:expected_checksum(x) for x in candidates}}
                    folder=logs/'test_grouped_run';stop=threading.Event()
                    def downloaded(state,tile,*args,**kwargs):
                        return engine.AutomationStageResult(state.run_id,tile,'download','success',engine.now_text(),engine.now_text())
                    real_execute=engine.execute_command_result
                    def stop_after_extract(state,tile,stage,*args,**kwargs):
                        result=real_execute(state,tile,stage,*args,**kwargs)
                        if stage=='extract':stop.set()
                        return result
                    with mock.patch.object(engine,'execute_download_result',side_effect=downloaded), \
                         mock.patch.object(engine,'execute_command_result',side_effect=stop_after_extract):
                        state=grouped.run_group_batch(project,batch,folder,False,stop,lambda _:None)
                    self.assertFalse(state.errors,state.errors);self.assertTrue(state.stopped)
                    stop.clear()
                    from swotflow_lite import runner
                    c['lite'].update(mode="automatic", prepare_one_ahead=True)
                    c['mosaic']['workers'] = 2
                    ready = []
                    with mock.patch.object(engine,'execute_download_result',side_effect=AssertionError('Resume redownloaded')):
                        state=runner.execute_batch(project,batch,folder,False,stop,lambda _:None,on_mosaic_ready=ready.append)
                    self.assertFalse(state.errors,state.errors)
                    store=VerificationStore(logs)
                    proofs=[p for p in store.artifacts().values() if p['stage']=='mosaic']
                    self.assertEqual(len(proofs),1)
                    proof=proofs[0];output=Path(proof['path'])
                    self.assertEqual(ready, [output.name])
                    from swotflow_lite.lookahead import files_for_batch
                    self.assertEqual(files_for_batch(project, batch, folder), {output: (proof["sha256"], batch["expected"])})
                    self.assertTrue(output.name.endswith('_n2.tif'))
                    self.assertEqual(proof['valid_source_count'], 2)
                    self.assertEqual(len(proof['sources']), 3)
                    from swotflow.processing.mosaic import read_mosaic_manifest
                    manifest_row = read_mosaic_manifest(logs/'mosaic_manifest.csv')[output.name]
                    self.assertEqual((manifest_row['input_count'],manifest_row['valid_source_count']), ('3','2'))
                    self.assertEqual(len(list(output.parent.glob('*.tif'))), 1)
                    self.assertIn('_'+token+'_',output.name)
                    self.assertEqual(proof['sources'],batch['expected'])
                    check=check_sources(store,output)
                    self.assertTrue(check['passed'],check)
                    self.assertEqual(check['totals']['overlap_cells'],23)
                    raster=gdal.Open(str(output));self.assertEqual(raster.GetGeoTransform()[1],100)
                    self.assertEqual(raster.GetMetadataItem('SWOTFLOW_VALID_SOURCE_COUNT'), '2')
                    self.assertEqual(raster.GetSpatialRef().GetAuthorityCode(None),str(epsg))
                    self.assertEqual(raster.GetRasterBand(1).ReadAsArray()[2,5],200)
                    self.assertEqual(raster.GetRasterBand(2).ReadAsArray()[2,5],1)
                    x, dx, sx, y, sy, dy = raster.GetGeoTransform()
                    grid = {"crsCode": f"EPSG:{epsg}",
                            "dimensions": {"width": raster.RasterXSize, "height": raster.RasterYSize},
                            "affineTransform": {"translateX": x, "translateY": y, "scaleX": dx,
                                                "scaleY": dy, "shearX": sx, "shearY": sy}}
                    raster=None
                    before=output.read_bytes();c['lite']['cleanup_intermediates']=True
                    with mock.patch.object(engine,'execute_download_result',side_effect=AssertionError('Cleanup Resume redownloaded')):
                        state=grouped.run_group_batch(project,batch,folder,False,stop,lambda _:None)
                    self.assertFalse(state.errors,state.errors)
                    self.assertFalse(list(raw.glob('*.nc')))
                    self.assertFalse(list(Path(c['processing']['extracted_geotiffs']).glob('*.tif')))
                    self.assertEqual(output.read_bytes(),before)
                    with mock.patch.object(engine,'execute_download_result',side_effect=AssertionError('Cleaned Resume redownloaded')), \
                         mock.patch.object(engine,'execute_command_result',side_effect=AssertionError('Cleaned Resume reprocessed')):
                        state=grouped.run_group_batch(project,batch,folder,False,stop,lambda _:None)
                    self.assertFalse(state.errors,state.errors)
                    app_python = os.environ.get("SWOTFLOW_TEST_APP_PYTHON")
                    if app_python:
                        # Exercise the supported two-interpreter Windows installation.
                        model.save_project(project)
                        code = ("import json,sys; from pathlib import Path; "
                                "batch,grid=json.load(sys.stdin); "
                                "from swotflow_lite.project import open_project; "
                                "from tests.test_lite_grouped_rasters import GroupedRasterTests; "
                                "GroupedRasterTests().check_cloud_handoff(open_project(Path(sys.argv[1])), "
                                "batch, Path(sys.argv[2]), Path(sys.argv[3]), grid)")
                        child = subprocess.run([app_python, "-B", "-c", code, str(project.root), str(folder), str(output)],
                            input=json.dumps([batch,grid]), text=True, capture_output=True, timeout=60)
                        self.assertEqual(child.returncode, 0, child.stdout + child.stderr)

    def check_cloud_handoff(self, project, batch, folder, output, grid):
        from swotflow_lite import lookahead, runner
        from tests.test_cloud_upload import FakeTransport, MemorySecrets
        class RasterTransport(FakeTransport):
            def operation(self, rid):
                result = super().operation(rid)
                if result.get("done") and "error" not in result:
                    name = self.operations[rid]["manifest"]["name"]
                    self.assets[name]["bands"] = [{"id": band, "grid": grid} for band in ("b1", "b2")]
                return result

        remote = RasterTransport()
        remote.complete_after = 0
        remote.ee.data.listAssets.side_effect = lambda _: {"assets": list(remote.assets.values())}
        remote.ee.data.listOperations.return_value = []
        remote.upload_isolated = remote.upload
        project.config.update(destination_parent="projects/example/assets/collection")
        project.config["cloud_upload"].update(project="example-project", bucket="fixture-staging")
        worker = runner.make_cloud_worker(project)
        try:
            worker.transport, worker.secrets = remote, MemorySecrets()
            worker.config.execution.task_poll_seconds = .05
            files = lookahead.files_for_batch(project, batch, folder)
            with mock.patch.object(runner, "make_cloud_worker", return_value=worker):
                result = lookahead.publish(project, batch, files, lambda _: None)
            self.assertEqual(result.return_code, 0, result.message)
            self.assertEqual(len(remote.assets), 1)
            asset, = remote.assets.values()
            self.assertEqual(asset["properties"]["swot_valid_source_count"], 2)
            self.assertEqual(asset["properties"]["swot_source_count"], 3)
            self.assertEqual(runner.verified_sources(project), batch["expected"])
            self.assertEqual(remote.objects, {})
            count, size, errors = runner.cleanup_verified_mosaics(project)
            self.assertFalse(errors, errors)
            self.assertGreater(count, 0)
            self.assertFalse(output.exists())
            self.assertFalse(output.with_suffix(".tfw").exists())
            self.assertEqual(runner.verified_sources(project), batch["expected"])
        finally:
            for handler in list(worker.logger.handlers):
                handler.close()
                worker.logger.removeHandler(handler)


if __name__=='__main__':unittest.main()
